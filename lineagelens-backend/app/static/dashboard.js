'use strict';
let _tok = null, _ref = null, _user = null, _mode = 'plus', _rTimer = null, _refreshPromise = null;
let _featureIntegrity = false, _featureAiBom = false;
let _riskTrendChart = null, _modelUsageChart = null, _tlChart = null, _devChart = null, _lastDashData = null;
let _alertPoll = null, _alertSeen = new Set(), _alertCount = 0, _mcpTimer = null, _lastUpdatedTimer = null;
let _asyncJobId = null, _asyncPollTimer = null, _dark = true;
window._currentPage = 0; window._pageSize = 20; window._totalRecords = 0; window._activeFilters = {};
const $ = id => document.getElementById(id);
const g = id => $(id)?.value || '';
const show = id => { $(id).style.display = 'flex'; };
const hide = id => { $(id).style.display = 'none'; };
const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const fd = iso => { if (!iso) return '—'; try { return new Date(iso).toLocaleString(undefined, {dateStyle: 'short', timeStyle: 'short'}); } catch { return iso; } };
const setMsg = (id, text, color) => { const el = $(id); if (el) { el.textContent = text; if (color) el.style.color = color; } };
const _spin = msg => `<div class="loading"><div class="spin" aria-hidden="true"></div> ${msg}</div>`;
const _chartColors = () => ({text: _dark ? '#94a3b8' : '#4a5568', grid: _dark ? '#2d4a6a' : '#cbd5e0'});
function currentWorkspaceId() { return window._workspaceId || _user?.workspaceId || _user?.workspace_id || ''; }
function riskBadge(score) {
  const cls = score >= 70 ? 'critical' : score >= 40 ? 'high' : score >= 20 ? 'medium' : 'low';
  return `<span class="rsk ${cls}">${score}</span>`;
}
const rs = (t, b) => `<div class="rsec"><div class="rsec-h">${esc(t)}</div><div class="rsec-b">${b}</div></div>`;
const kv = (k, v) => (v == null || v === '') ? '' : `<div class="kk">${esc(k)}</div><div class="kv-v">${esc(String(v))}</div>`;
const mc = (lbl, val, cls) => `<div class="mcard"><div class="mlabel">${esc(lbl)}</div><div class="mval ${cls}">${val}</div></div>`;
const tw = (t, inner) => `<div class="twrap"><div class="thead-row"><span class="ttitle">${esc(t)}</span></div>${inner}</div>`;
const metricCard = (l, v) => `<div class="card" style="text-align:center;padding:12px 8px"><div style="font-size:11px;color:var(--muted);margin-bottom:4px">${esc(l)}</div><div style="font-size:18px;font-weight:700">${esc(v)}</div></div>`;
const _dateRange = (fid, tid) => {const b = {workspaceId: _user?.workspaceId}; const df = g(fid), dt = g(tid); if (df) b.dateFrom = new Date(df).toISOString(); if (dt) b.dateTo = new Date(dt + 'T23:59:59').toISOString(); return b;};
const _triggerDownload = (blob, filename) => {const url = URL.createObjectURL(blob), a = document.createElement('a'); a.href = url; a.download = filename; document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);};
async function req(method, path, body, noRefresh) {
  const headers = {'Content-Type': 'application/json'};
  if (_tok) headers.Authorization = `Bearer ${_tok}`;
  const res = await fetch(path, {method, headers, body: body ? JSON.stringify(body) : undefined});
  if (res.status === 401 && !noRefresh) { if (await tryRefresh()) return req(method, path, body, true); doLogout(); return null; }
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) { const d = await res.json(); if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`); return d; }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res;
}
async function tryRefresh() {
  if (!_ref) return false;
  if (_refreshPromise) return _refreshPromise;
  _refreshPromise = (async () => {try {const d = await req('POST', '/auth/refresh', {refreshToken: _ref}, true); if (!d) return false; setTok(d.accessToken, d.refreshToken, d.expiresInSeconds); return true;} catch { return false; } finally { _refreshPromise = null; }})();
  return _refreshPromise;
}
function setTok(tok, ref, exp) { _tok = tok; _ref = ref || _ref; clearTimeout(_rTimer); if (exp > 60) _rTimer = setTimeout(tryRefresh, (exp - 45) * 1000); }
function clearTok() { _tok = null; _ref = null; _user = null; clearTimeout(_rTimer); }
function showLogin(e) { e?.preventDefault(); show('v-login'); hide('v-reg'); hide('v-app'); }
function showReg(e) { e?.preventDefault(); hide('v-login'); show('v-reg'); hide('v-app'); }
function showApp() { hide('v-login'); hide('v-reg'); show('v-app'); }
function setAl(id, msg, type = 'err') { $(id).innerHTML = msg ? `<div class="al ${type}">${esc(msg)}</div>` : ''; }
async function _doAuth(mode) {
  const isReg = mode === 'register', alId = isReg ? 'al-reg' : 'al-login';
  setAl(alId, '');
  const ws = g(isReg ? 'r-ws' : 'l-ws'), un = g(isReg ? 'r-user' : 'l-user'), pw = g(isReg ? 'r-pass' : 'l-pass');
  if (isReg ? (!ws || !un || !pw) : (!un || !pw)) { setAl(alId, isReg ? 'All fields required.' : 'Username and password required.'); return; }
  try {
    const body = ws ? {username: un, password: pw, workspaceId: ws} : {username: un, password: pw};
    const d = await req('POST', `/auth/${mode}`, body, true);
    if (!d.accessToken || !d.refreshToken || !d.user) { setAl(alId, 'Invalid server response.'); return; }
    setTok(d.accessToken, d.refreshToken, d.expiresInSeconds); _user = d.user; await initApp();
  } catch (e) { setAl(alId, e.message); }
}
const doLogin = () => _doAuth('login');
const doRegister = () => _doAuth('register');
function _clearTimers() {for (const id of [_mcpTimer, _lastUpdatedTimer, _alertPoll, _asyncPollTimer]) if (id) clearInterval(id); _mcpTimer = _lastUpdatedTimer = _alertPoll = _asyncPollTimer = null;}
async function doLogout() { try { await req('POST', '/auth/logout', {}); } catch {} _clearTimers(); clearTok(); showLogin(); }
async function _loadHealthFlags() {try {const h = await fetch('/health').then(r => r.json()); _mode = h.productMode || 'plus'; const feat = h.features || {}; _featureIntegrity = feat.provenanceIntegrity ?? (_mode === 'plus' || _mode === 'max'); _featureAiBom = feat.aiBomExport ?? (_mode === 'plus' || _mode === 'max');} catch {}}
function _setupAuthenticatedUI() {
  $('uname').textContent = _user.username;
  const rb = $('role-bdg'); rb.textContent = _user.role; rb.className = `role-badge${_user.role === 'admin' ? ' adm' : ''}`;
  const mb = $('mode-bdg'); mb.textContent = _mode; mb.className = `tier-badge ${_mode}`;
  if (_user.role === 'admin') {document.querySelectorAll('.adm-nav').forEach(t => { t.style.display = 'flex'; }); ['invite-box', 'policy-config-section', 'alert-config-section'].forEach(id => { $(id).style.display = 'block'; });}
  for (const tier of ['plus', 'max']) {
    document.querySelectorAll(`.nav-item[data-requires="${tier}"]`).forEach(t => { if (!hasTierAccess(tier)) t.classList.add('nav-locked'); });
  }
  showApp(); go('dashboard'); loadPolicies(); loadAlertConfigs(); checkMcp();
  _mcpTimer = setInterval(checkMcp, 60000);
  startAlertPoll();
  _lastUpdatedTimer = setInterval(updateLastUpdatedText, 30000);
}
async function initApp() {_clearTimers(); if (!_user) { try { _user = await req('GET', '/auth/me'); } catch { showLogin(); return; } } await _loadHealthFlags(); _setupAuthenticatedUI();}
function hasTierAccess(required) {if (!required) return true; if (required === 'admin') return _user?.role === 'admin'; if (required === 'plus') return _mode === 'plus' || _mode === 'max'; return required === 'max' ? _mode === 'max' : true;}
const _VIEW_LABELS = {
  dashboard: 'Overview', timeline: 'Timeline', graph: 'Graph', alerts: 'Live Feed', search: 'Search',
  record: 'Record Viewer', reviews: 'Reviews', quality: 'Quality', developers: 'Developer Activity',
  team: 'Team', workspace: 'Workspace', github: 'GitHub CI', mcp: 'MCP Server', export: 'Export',
  'scheduled-reports': 'Digests', sso: 'SSO / OIDC', routing: 'Model Routing', retention: 'Retention & Redaction'
};
const _setTopbarBreadcrumb = name => { const el = $('topbar-breadcrumb'); if (el) el.textContent = _VIEW_LABELS[name] || name; };
const _TIER_BENEFITS = {
  plus: ['Team workspaces with admin / member roles (RBAC)', 'Review queue, comments & full audit log', 'Reports, webhooks & scoped API keys', 'MCP server for Claude Code / Cursor / Continue', 'GitHub CI gate to block high-risk AI code'],
  max: ['SSO / OIDC single sign-on (Okta, Auth0, Azure AD)', 'Retention & redaction policies (auto-purge old prompts)', 'Semantic / vector search across AI-generated code', 'Neo4j graph lineage — track how code blocks evolve', 'Org-wide policy enforcement & larger audit exports', 'Kubernetes / Helm deployment']
};
function showUpgradePanel(name, required) {
  document.querySelectorAll('.nav-item').forEach(t => t.classList.toggle('on', t.dataset.t === name));
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('on', v.id === 'upgrade-panel'));
  const tierNames = {plus: 'Plus', max: 'Max', admin: 'Admin'}, viewLabel = _VIEW_LABELS[name] || name, tierName = tierNames[required] || required;
  if ($('upgrade-title')) $('upgrade-title').textContent = viewLabel;
  if ($('upgrade-body')) $('upgrade-body').textContent = `${viewLabel} requires LineageLens ${tierName} or higher. Contact your admin to upgrade.`;
  const badgeEl = $('upgrade-tier-needed');
  if (badgeEl) { badgeEl.textContent = tierName; badgeEl.className = `tier-badge ${required}`; }
  const wrap = $('upgrade-features-wrap'), head = $('upgrade-features-head'), list = $('upgrade-features'), benefits = _TIER_BENEFITS[required];
  if (wrap && head && list && benefits) {
    head.textContent = `Everything in ${tierName}:`;
    list.innerHTML = benefits.map(b => `<li>${esc(b)}</li>`).join('');
    wrap.style.display = 'block';
  } else if (wrap) wrap.style.display = 'none';
  _setTopbarBreadcrumb(name);
}
const _VIEW_LOADERS = {
  dashboard: loadDash, timeline: loadTimeline, graph: loadGraph, developers: loadDeveloperActivity,
  reviews: loadReviews, alerts: () => { window._currentPage = 0; clearAlertBadge(); loadAlerts(); },
  team: loadTeam, record: loadRec, quality: () => { loadQuality(); loadLlmStatus(); },
  search: () => { window._currentPage = 0; $('s-kw').focus(); }, github: loadGithubConfig,
  mcp: loadMcp, 'scheduled-reports': loadDigests, sso: loadSsoProviders,
  workspace: loadWorkspace, routing: loadRouting, retention: loadRetention
};
function go(name) {
  document.querySelectorAll('.nav-item').forEach(t => t.classList.toggle('on', t.dataset.t === name));
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('on', v.id === `t-${name}`));
  _setTopbarBreadcrumb(name);
  _VIEW_LOADERS[name]?.();
}
function setDataSourceBadge(status) {
  const el = $('data-source-badge'); if (!el) return;
  const labels = {backend: 'Backend', cached: 'Cached', unavailable: 'Unavailable'};
  el.innerHTML = `<span class="ds-badge ${status}">${labels[status] || 'Unavailable'}</span>`;
  if (status === 'backend') { window._lastUpdated = Date.now(); updateLastUpdatedText(); }
}
function updateLastUpdatedText() {
  const el = $('ds-last-updated'); if (!el || !window._lastUpdated) return;
  const secs = Math.round((Date.now() - window._lastUpdated) / 1000), mins = Math.round(secs / 60);
  el.textContent = secs < 60 ? `Last updated: ${secs} second${secs === 1 ? '' : 's'} ago` : `Last updated: ${mins} minute${mins === 1 ? '' : 's'} ago`;
}
async function loadDash() {
  const el = $('dash-body'); el.innerHTML = _spin('Loading…');
  try {
    const d = await req('POST', '/insights/dashboard', _dateRange('d-from', 'd-to'));
    el.innerHTML = buildDash(d); setDataSourceBadge('backend');
    loadRiskTrend(); loadModelUsage(); loadTokenCost(); loadRoutingSavings();
    if (_featureIntegrity) loadIntegrityCard();
  } catch (e) { el.innerHTML = `<div class="al err">Dashboard error: ${esc(e.message)}</div>`; setDataSourceBadge('unavailable'); }
}
async function loadRiskTrend() {
  const sec = $('risk-trend-section'), ph = $('risk-trend-placeholder'), cv = $('riskTrendChart');
  if (!sec) return;
  sec.style.display = 'block'; ph.style.display = 'none'; cv.style.display = 'block';
  try {
    const now = new Date(), from = new Date(now); from.setDate(from.getDate() - 30);
    const d = await req('POST', '/analytics/risk-trend', {workspaceId: _user?.workspaceId, dateFrom: from.toISOString(), dateTo: now.toISOString(), bucket: 'day'});
    const buckets = d.results || d.buckets || d.data || [];
    if (!buckets.length) { cv.style.display = 'none'; ph.style.display = 'block'; return; }
    const c = _chartColors(), series = [['Critical', 'critical', '#ef4444', '239,68,68'], ['High', 'high', '#f97316', '249,115,22'], ['Medium', 'medium', '#f59e0b', '245,158,11'], ['Low', 'low', '#22c55e', '34,197,94']];
    if (_riskTrendChart) _riskTrendChart.destroy();
    _riskTrendChart = new Chart(cv.getContext('2d'), {
      type: 'line',
      data: {
        labels: buckets.map(b => b.period ? new Date(b.period).toLocaleDateString() : (b.date || b.bucket || b.label || '')),
        datasets: series.map(([label, key, borderColor, rgb]) => ({label, data: buckets.map(b => b[key] || 0), borderColor, backgroundColor: `rgba(${rgb},.1)`, borderWidth: 2, pointRadius: 2, tension: 0.3, fill: true}))
      },
      options: {responsive: true, maintainAspectRatio: false, interaction: {mode: 'index', intersect: false}, plugins: {legend: {labels: {color: c.text, font: {size: 12}}}}, scales: {x: {ticks: {color: c.text, maxRotation: 45}, grid: {color: c.grid}}, y: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.grid}}}}
    });
  } catch { cv.style.display = 'none'; ph.style.display = 'block'; }
}
async function loadModelUsage() {
  const sec = $('model-usage-section'), ph = $('model-usage-placeholder'), cv = $('modelUsageChart');
  if (!sec) return;
  sec.style.display = 'block'; ph.style.display = 'none'; cv.style.display = 'block';
  try {
    const now = new Date(), from = new Date(now); from.setDate(from.getDate() - 30);
    const d = await req('POST', '/analytics/model-usage', {workspaceId: _user?.workspaceId, dateFrom: from.toISOString(), dateTo: now.toISOString()});
    const rows = d.results || d.models || d.data || [];
    if (!rows.length) { cv.style.display = 'none'; ph.style.display = 'block'; return; }
    const labels = rows.map(r => r.model_name || r.model || ''), counts = rows.map(r => r.record_count || r.count || 0);
    const avgRisks = rows.map(r => r.avg_risk_score != null ? Number(r.avg_risk_score).toFixed(3) : '—'), c = _chartColors();
    if (_modelUsageChart) _modelUsageChart.destroy();
    _modelUsageChart = new Chart(cv.getContext('2d'), {
      type: 'bar',
      data: {labels, datasets: [{label: 'Records', data: counts, backgroundColor: 'rgba(59,130,246,.55)', borderColor: '#3b82f6', borderWidth: 1}]},
      options: {
        indexAxis: 'y', responsive: true, maintainAspectRatio: false,
        plugins: {legend: {labels: {color: c.text, font: {size: 12}}}, tooltip: {callbacks: {afterLabel: ctx => avgRisks[ctx.dataIndex] !== '—' ? `Avg risk: ${avgRisks[ctx.dataIndex]}` : ''}}},
        scales: {x: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.grid}}, y: {ticks: {color: c.text}, grid: {color: c.grid}}}
      }
    });
    const dl = $('model-datalist'); if (dl) dl.innerHTML = labels.map(l => `<option value="${esc(l)}">`).join('');
  } catch { cv.style.display = 'none'; ph.style.display = 'block'; }
}
async function loadTokenCost() {
  try {
    const d = await req('POST', '/analytics/token-cost', {workspaceId: _user?.workspaceId});
    if ($('totalTokens') && d.total_tokens != null) $('totalTokens').textContent = Number(d.total_tokens).toLocaleString();
    if ($('totalCostUsd') && d.total_cost_usd != null) $('totalCostUsd').textContent = `$${Number(d.total_cost_usd).toFixed(2)}`;
  } catch {}
}
async function loadRoutingSavings() {
  try {
    const d = await req('GET', '/analytics/routing-savings');
    if ($('routingSavings') && d.savings_usd_30d != null) $('routingSavings').textContent = `$${Number(d.savings_usd_30d).toFixed(4)}`;
    if ($('routingSavingsSub') && d.routed_requests_30d != null) $('routingSavingsSub').textContent = `${Number(d.routed_requests_30d).toLocaleString()} routed requests`;
  } catch {}
}
function buildDash(d) {
  const gs = d.summary || d.governanceSummary || {};
  const pct = v => v == null ? '—' : ((typeof v === 'number' && v <= 1 ? v * 100 : Number(v)).toFixed(1) + '%');
  const num = v => v == null ? '—' : Number(v).toLocaleString();
  const rCls = v => { const n = Number.parseFloat(v); return n >= .7 ? 'danger' : n >= .4 ? 'warn' : 'ok'; };
  const hr = gs.highRiskRecords ?? gs.highRiskCount ?? 0, cr = gs.criticalRecords ?? gs.criticalCount ?? 0;
  let h = buildDashboardWarnings(d.warnings || d.coverageWarnings || []);
  h += `<div class="mgrid">${mc('Total Records', num(gs.totalRecords), 'accent')}${mc('Prompt Capture', pct(gs.promptCaptureRate), (gs.promptCaptureRate || 0) < .5 ? 'warn' : 'ok')}${mc('Avg Risk', pct(gs.avgRiskScore), rCls(gs.avgRiskScore))}${mc('High Risk', num(hr), hr > 0 ? 'danger' : 'ok')}${mc('Critical', num(cr), cr > 0 ? 'danger' : 'ok')}${mc('Files', num(gs.uniqueFiles), '')}${mc('Models', num(gs.uniqueModels), '')}${mc('AI Lines Added', num(gs.totalNetAddedLines ?? gs.aiNetLinesAdded), 'accent')}${mc('Team Members', num(gs.teamMemberCount ?? d.memberStats?.length), '')}${mc('Agent Sessions', num(gs.uniqueAgentSessions ?? gs.agentSessionCount), '')}<div class="mcard"><div class="mlabel">Total Tokens</div><div class="mval accent" id="totalTokens">—</div><div class="msublabel" id="totalCostUsd"></div></div><div class="mcard"><div class="mlabel">AI Cost Saved by Routing (30d)</div><div class="mval accent" id="routingSavings">—</div><div class="msublabel" id="routingSavingsSub">model routing savings estimate</div></div></div>`;
  if (d.complianceControls?.length) {
    h += '<div class="cgrid">' + d.complianceControls.map(c => {
      const dc = c.status === 'pass' ? 'ok' : (c.status === 'warn' || c.status === 'warning') ? 'warn' : 'fail';
      return `<div class="ccard"><div class="cname"><span class="dot ${dc}"></span>${esc(c.title || c.name || '')}</div><div class="cval">${esc(String(c.metric ?? ''))}</div><div class="csub">${esc(c.summary || '')}</div></div>`;
    }).join('') + '</div>';
  }
  if (d.highRiskRecords?.length) {
    h += tw('High-Risk Records', `<table><thead><tr><th>File</th><th>Risk</th><th>Model</th><th>Timestamp</th><th>Tool</th><th></th></tr></thead><tbody>` + d.highRiskRecords.map(r => {
      const lvl = (r.riskLevel || (r.riskAssessment || {}).level || '').toLowerCase();
      return `<tr><td><code>${esc(r.filePath || '')}</code></td><td>${lvl ? `<span class="rsk ${lvl}">${esc(lvl)}</span>` : ''}</td><td>${esc(r.model || r.modelName || '')}</td><td>${fd(r.timestampIso)}</td><td>${esc(r.toolName || ((r.normalizedEvent || {}).source || {}).toolName || '')}</td><td><button class="s btn-sm" data-action="open-rec" data-uuid="${esc(r.uuid || '')}">View</button></td></tr>`;
    }).join('') + '</tbody></table>');
  }
  const hotspots = d.fileHotspots || d.hotspots || [];
  if (hotspots.length) h += tw('File Hotspots', `<table><thead><tr><th>File</th><th>Records</th><th>High Risk</th><th>Avg Risk</th><th>Last AI Change</th></tr></thead><tbody>` + hotspots.map(f => `<tr><td><code>${esc(f.filePath || f.fileName || '')}</code></td><td>${num(f.recordCount)}</td><td>${(f.highRiskCount || 0) > 0 ? `<span class="rsk high">${num(f.highRiskCount)}</span>` : num(f.highRiskCount || 0)}</td><td>${pct(f.avgRiskScore ?? f.avgRisk)}</td><td>${fd(f.latestTimestampIso || f.lastAiChangeDate)}</td></tr>`).join('') + '</tbody></table>');
  if (d.modelAnalytics?.length) h += tw('Model Analytics', `<table><thead><tr><th>Model</th><th>Records</th><th>Prompt Capture</th><th>Avg Risk</th><th>High Risk</th></tr></thead><tbody>` + d.modelAnalytics.map(m => `<tr><td>${esc(m.model || m.modelName || '')}</td><td>${num(m.recordCount ?? m.insertions)}</td><td>${pct(m.promptCaptureRate)}</td><td>${pct(m.avgRiskScore ?? m.avgRisk)}</td><td>${num(m.highRiskCount)}</td></tr>`).join('') + '</tbody></table>');
  if (d.riskTrends?.length) h += tw('Risk Trends', `<table><thead><tr><th>Period</th><th>Records</th><th>High Risk</th><th>Avg Risk</th><th>Prompt Capture</th></tr></thead><tbody>` + d.riskTrends.map(t => `<tr><td>${esc(t.bucketLabel || '')}</td><td>${num(t.recordCount)}</td><td>${num(t.highRiskCount)}</td><td>${pct(t.avgRiskScore ?? t.avgRisk)}</td><td>${pct(t.promptCaptureRate)}</td></tr>`).join('') + '</tbody></table>');
  if (_featureIntegrity) h += '<div id="integrity-card-section" class="twrap" style="margin-top:12px"></div>';
  return h || '<div class="empty">No data yet. Start capturing AI insertions and refresh.</div>';
}
function buildDashboardWarnings(warnings) {
  return (!Array.isArray(warnings) || !warnings.length) ? '' : `<div class="al warn" style="margin-bottom:12px"><strong>Coverage warning:</strong><ul style="margin:6px 0 0 18px;padding:0">${warnings.map(w => `<li>${esc(w)}</li>`).join('')}</ul></div>`;
}
async function loadIntegrityCard() {
  const ws = _user?.workspaceId, sec = $('integrity-card-section');
  if (!ws || !sec) return;
  sec.innerHTML = `<div style="padding:10px 14px;font-size:13px;color:var(--muted)"><div class="spin" aria-hidden="true"></div> Checking chain…</div>`;
  try {
    const d = await req('GET', `/integrity/verify?workspace_id=${encodeURIComponent(ws)}`);
    const ok = !!d.ok, checked = Number(d.records_checked ?? 0), brk = d.first_break_uuid ? esc(String(d.first_break_uuid)) : '';
    const statusLabel = ok ? `Chain intact · ${checked} record${checked === 1 ? '' : 's'} verified` : `Chain break at ${brk}`;
    const btn = _featureAiBom ? `<button class="s btn-sm" style="margin-left:auto" data-action="export-aibom">Export AI‑BOM</button>` : '';
    sec.innerHTML = `<div class="thead-row"><span class="ttitle">Provenance Integrity</span>${btn}</div><div style="padding:10px 14px;display:flex;align-items:center;gap:10px;font-size:13px"><span class="dot ${ok ? 'ok' : 'fail'}" style="flex-shrink:0"></span><span>${statusLabel}</span><span style="margin-left:auto;font-size:12px;color:var(--muted)">${checked} checked</span></div>`;
  } catch (e) { sec.innerHTML = `<div style="padding:10px 14px;font-size:13px;color:var(--muted)">Integrity check unavailable: ${esc(e.message)}</div>`; }
}
async function exportAiBom() {
  const ws = _user?.workspaceId; if (!ws) return;
  try {
    const d = await req('POST', `/integrity/aibom?workspace_id=${encodeURIComponent(ws)}`);
    _triggerDownload(new Blob([JSON.stringify(d, null, 2)], {type: 'application/json'}), `aibom-${esc(ws.slice(0, 8))}-${new Date().toISOString().slice(0, 10)}.json`);
  } catch (e) { alert(`AI-BOM export failed: ${e.message}`); }
}
function applyAdvancedFilters() {
  const af = {};
  if (g('af-risk')) af.risk_level = g('af-risk');
  if (g('af-model')) af.model_name = g('af-model');
  if (g('af-from')) af.date_from = new Date(g('af-from')).toISOString();
  if (g('af-to')) af.date_to = new Date(g('af-to') + 'T23:59:59').toISOString();
  if (g('af-capture')) af.capture_status = g('af-capture');
  if ($('af-has-prompt').checked) af.has_prompt = true;
  window._activeFilters = af; window._currentPage = 0; doSearch();
}
function clearAdvancedFilters() {window._activeFilters = {}; for (const id of ['af-risk', 'af-model', 'af-from', 'af-to', 'af-capture']) $(id).value = ''; $('af-has-prompt').checked = false; window._currentPage = 0; doSearch();}
function changePage(delta) {const totalPages = Math.max(1, Math.ceil(window._totalRecords / window._pageSize)); window._currentPage = Math.max(0, Math.min(window._currentPage + delta, totalPages - 1)); doSearch();}
function changePageSize() { window._pageSize = Number.parseInt($('pageSize').value, 10) || 20; window._currentPage = 0; doSearch(); }
function updatePagination(total) {
  window._totalRecords = total || 0;
  const totalPages = Math.max(1, Math.ceil(window._totalRecords / window._pageSize));
  if ($('search-pagination')) $('search-pagination').style.display = window._totalRecords > 0 ? 'flex' : 'none';
  if ($('pageInfo')) $('pageInfo').textContent = `Page ${window._currentPage + 1} of ${totalPages} (${window._totalRecords} records)`;
  if ($('prevPage')) $('prevPage').disabled = window._currentPage === 0;
  if ($('nextPage')) $('nextPage').disabled = window._currentPage >= totalPages - 1;
}
async function doSearch() {
  const el = $('search-body'); el.innerHTML = _spin('Searching…');
  try {
    const body = {workspace_id: _user?.workspaceId, limit: window._pageSize, offset: window._currentPage * window._pageSize};
    if (g('s-kw')) body.keywords = g('s-kw');
    if (g('s-model')) body.model = g('s-model');
    if (g('s-file')) body.file_path = g('s-file');
    if (g('s-from')) { const d = new Date(g('s-from')); if (!isNaN(d.getTime())) body.date_from = d.toISOString(); }
    if (g('s-to')) { const d = new Date(g('s-to') + 'T23:59:59'); if (!isNaN(d.getTime())) body.date_to = d.toISOString(); }
    Object.assign(body, window._activeFilters);
    const d = await req('POST', '/search', body), rsList = d.results || d || [];
    updatePagination(d.total != null ? d.total : rsList.length);
    if (!rsList.length) { el.innerHTML = '<div class="empty">No results found.</div>'; return; }
    el.innerHTML = rsList.map(r => {
      const src = (r.normalizedEvent || {}).source || {}, lvl = ((r.riskAssessment || {}).level || '').toLowerCase();
      const score = r.similarityScore == null ? '' : ` · ${Number(r.similarityScore).toFixed(3)}`;
      const tagHtml = (r.tags || []).length ? `<div class="tags-row">${r.tags.map(t => `<span class="tag-pill">${esc(t)}</span>`).join('')}</div>` : '';
      return `<div class="ritem" role="button" tabindex="0" data-action="open-rec" data-uuid="${esc(r.uuid || '')}"><div class="rmeta"><span>📄 ${esc(r.filePath || '—')}</span><span>🤖 ${esc(r.modelName || src.adapterName || '—')}</span><span>🕐 ${fd(r.timestampIso)}</span>${lvl ? `<span class="rsk ${lvl}">${esc(lvl)}</span>` : ''}<span>${score}</span></div>${r.insertedCode ? `<code class="code-snip">${esc(r.insertedCode.slice(0, 200))}</code>` : ''}${tagHtml}</div>`;
    }).join('');
  } catch (e) { el.innerHTML = `<div class="al err">${esc(e.message)}</div>`; }
}
const openRec = uuid => openModal(uuid);
function openModal(uuid) {
  const mb = $('modal-body'); mb.innerHTML = _spin('Loading…');
  $('rec-modal').classList.add('open'); document.body.style.overflow = 'hidden';
  document.querySelector('#rec-modal .modal')?.focus();
  req('GET', `/provenance/${encodeURIComponent(uuid)}`).then(r => { mb.innerHTML = buildRec(r.record || r); }).catch(e => { mb.innerHTML = `<div class="al err">${esc(e.message)}</div>`; });
}
function closeModal() {$('rec-modal').classList.remove('open'); document.body.style.overflow = ''; if ($('exp-result')) $('exp-result').innerHTML = ''; if ($('exp-status')) $('exp-status').textContent = '';}
function openRecTab(uuid) { $('rec-uuid').value = uuid; closeModal(); go('record'); loadRec(); }
async function loadRec() {
  const uuid = g('rec-uuid').trim(), el = $('rec-body');
  if (!uuid) { el.innerHTML = '<div class="al info">Enter a UUID above to load a record.</div>'; return; }
  el.innerHTML = _spin('Loading record…');
  try { const r = await req('GET', `/provenance/${encodeURIComponent(uuid)}`); el.innerHTML = buildRec(r.record || r); } catch (e) { el.innerHTML = `<div class="al err">${esc(e.message)}</div>`; }
}
function buildRec(r) {
  const ev = r.normalizedEvent || {}, src = ev.source || {}, diff = ev.diff || {}, model = ev.model || {};
  const risk = r.riskAssessment || {}, snap = r.contextSnapshot || {}, cap = ev.capture || {};
  const lvl = (risk.level || risk.riskLevel || '').toLowerCase();
  let h = rs('Overview', `<div class="kv">${kv('UUID', r.uuid)}${kv('Timestamp', fd(r.timestampIso))}${kv('File', r.filePath)}${kv('Model', r.modelName || model.name)}${kv('Tool', src.toolName)}${kv('Adapter', src.adapterName)}${kv('Net Lines', diff.netAddedLines ?? r.netAddedLines)}${kv('Prompt Status', cap.promptStatus)}${lvl ? `<div class="kk">Risk</div><div class="kv-v"><span class="rsk ${lvl}">${esc(lvl)}</span></div>` : ''}</div>`);
  const confData = (ev.confidence && ev.confidence.value != null) ? ev.confidence : (r.confidenceValue != null ? {value: r.confidenceValue, level: r.confidenceLevel} : null);
  const breakdown = r.confidenceBreakdown || (ev.confidence && ev.confidence.evidence) || [];
  if (confData) {
    const cv = Number(confData.value).toFixed(3), cl = confData.level || '';
    const clColor = {very_high: 'var(--emerald)', high: 'var(--cyan)', medium: 'var(--amber)', low: 'var(--rose)'}[cl] || 'var(--text2)';
    const thS = 'padding:4px 8px;border-bottom:1px solid var(--border)';
    const bdHtml = !breakdown.length ? '' : `<table style="width:100%;border-collapse:collapse;margin-top:10px;font-size:12px"><thead><tr style="color:var(--text2)"><th style="text-align:left;${thS}">Signal</th><th style="text-align:left;${thS}">Value</th><th style="text-align:right;${thS}">Weight</th><th style="text-align:right;${thS}">Contribution</th><th style="text-align:left;${thS}">Rationale</th></tr></thead><tbody>${breakdown.map(e => `<tr><td style="${thS};color:var(--accent2);font-weight:600">${esc(e.signal || '')}</td><td style="${thS}">${esc(String(e.value ?? '—'))}</td><td style="${thS};text-align:right">${Number(e.weight || 0).toFixed(2)}</td><td style="${thS};text-align:right;color:var(--cyan2)">${Number(e.contribution || 0).toFixed(4)}</td><td style="${thS};color:var(--text2)">${esc(e.rationale || '')}</td></tr>`).join('')}</tbody></table>`;
    h += rs('Confidence', `<div><span style="font-size:20px;font-weight:800;color:${clColor}">${cv}</span><span class="badge badge-alert" style="margin-left:8px;vertical-align:middle">${esc(cl.replace('_', ' '))}</span><span style="font-size:12px;color:var(--text2);margin-left:8px">weighted_evidence_v1</span>${bdHtml}</div>`);
  }
  if ((r.tags || []).length) h += rs('Tags', `<div class="tags-row">${r.tags.map(t => `<span class="tag-pill">${esc(t)}</span>`).join('')}</div>`);
  if (r.insertedCode) h += rs('Inserted Code', `<pre>${esc(r.insertedCode.slice(0, 3000))}</pre>`);
  if (r.promptMessages) {
    const ph = typeof r.promptMessages === 'string' ? `<pre>${esc(r.promptMessages.slice(0, 3000))}</pre>`
      : Array.isArray(r.promptMessages) ? r.promptMessages.slice(0, 5).map(m => {
        const c = typeof m.content === 'string' ? m.content : JSON.stringify(m.content, null, 2);
        return `<div style="margin-bottom:10px"><div style="font-size:11px;color:var(--text2);text-transform:uppercase;margin-bottom:4px">${esc(m.role || '')}</div><pre>${esc(c.slice(0, 1500))}</pre></div>`;
      }).join('') : '';
    h += rs('Prompt', ph);
  }
  if (Object.keys(snap).length) h += rs('Context Snapshot', `<pre>${esc(JSON.stringify(snap, null, 2))}</pre>`);
  return h + `<div style="margin-top:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap"><button class="p" data-action="explain-rec" data-uuid="${esc(r.uuid || '')}">✨ Explain with AI</button><button class="s" data-action="open-rec-tab" data-uuid="${esc(r.uuid || '')}">Open in Record Viewer</button><span id="exp-status" style="font-size:12px;color:var(--text2)" role="status" aria-live="polite"></span></div><div id="exp-result" style="margin-top:12px"></div>`;
}
async function doExplain(uuid) {
  $('exp-status').textContent = 'Generating…'; $('exp-result').innerHTML = '';
  try {
    const d = await req('POST', '/explain', {uuid, workspace_id: _user?.workspaceId});
    $('exp-status').textContent = '';
    let html = rs('AI Explanation', `<pre style="white-space:pre-wrap">${esc(d.explanation || d.text || JSON.stringify(d))}</pre>`);
    if (d.source === 'fallback') html += `<div style="margin-top:10px;padding:10px 14px;background:rgba(245,158,11,.1);border:1px solid var(--amber);border-radius:8px;font-size:13px"><b style="color:var(--amber)">Fallback mode</b> — No LLM API key configured.<button class="s btn-sm" style="margin-left:10px" data-action="go-quality-llm">Configure LLM key</button></div>`;
    $('exp-result').innerHTML = html;
  } catch (e) { $('exp-status').textContent = ''; $('exp-result').innerHTML = `<div class="al err">${esc(e.message)}</div>`; }
}
async function loadLlmStatus() { try { const d = await req('GET', '/explain/llm-status'); if ($('llm-banner') && !d.configured) $('llm-banner').style.display = 'block'; } catch {} }
async function saveLlmKey() {
  const key = g('llm-key-input').trim(), model = g('llm-model-input').trim();
  if (!key) { setMsg('llm-key-msg', 'API key is required.', 'var(--err)'); return; }
  try {await req('POST', '/admin/llm-key', {api_key: key, model: model || undefined}); setMsg('llm-key-msg', 'Saved.', 'var(--ok)'); $('llm-banner').style.display = 'none'; $('llm-setup-card').style.display = 'none'; $('llm-key-input').value = '';} catch (e) { setMsg('llm-key-msg', e.message || 'Save failed.', 'var(--err)'); }
}
async function _downloadWithStatus(url, alId, fallbackName, okMsg) {
  setAl(alId, ''); setAl(alId, 'Preparing export…', 'info');
  try {
    const res = await fetch(url, {headers: {Authorization: `Bearer ${_tok}`}});
    if (!res.ok) { const d = await res.json().catch(() => ({})); throw new Error(d.detail || `HTTP ${res.status}`); }
    const count = res.headers.get('X-Record-Count') || '?';
    _triggerDownload(await res.blob(), fallbackName);
    setAl(alId, okMsg(count), 'ok');
  } catch (e) { setAl(alId, e.message); }
}
function doExport() {
  const p = new URLSearchParams();
  if (g('e-from')) p.set('dateFrom', new Date(g('e-from')).toISOString());
  if (g('e-to')) p.set('dateTo', new Date(g('e-to') + 'T23:59:59').toISOString());
  if (g('e-dev')) p.set('developer', g('e-dev'));
  if (g('e-file')) p.set('filePath', g('e-file'));
  return _downloadWithStatus(`/export/audit?${p}`, 'al-export', `lineagelens-audit-${new Date().toISOString().slice(0, 10)}.csv`, c => `Downloaded ${c} records.`);
}
function doAgentTraceExport() {
  const fmt = g('at-format') || 'jsonl', p = new URLSearchParams({format: fmt}), ext = fmt === 'csv' ? 'csv' : fmt === 'json' ? 'json' : 'jsonl';
  if (g('at-tool')) p.set('toolName', g('at-tool'));
  if (g('at-conf')) p.set('minConfidence', g('at-conf'));
  return _downloadWithStatus(`/export/agent-trace?${p}`, 'al-at-export', `lineagelens-agent-trace-${new Date().toISOString().slice(0, 10)}.${ext}`, c => `Downloaded ${c} agent trace records.`);
}
function onImportFileChange(input) {const name = input.files?.[0]?.name || ''; $('at-import-filename').textContent = name || 'No file chosen'; $('at-import-btn').disabled = !name;}
async function doAgentTraceImport() {
  setAl('al-at-import', '');
  const fi = $('at-import-file'), file = fi?.files?.[0];
  if (!file) { setAl('al-at-import', 'No file selected.'); return; }
  setAl('al-at-import', 'Uploading…', 'info');
  try {
    const form = new FormData(); form.append('file', file);
    const res = await fetch('/import/agent-trace', {method: 'POST', headers: {Authorization: `Bearer ${_tok}`}, body: form});
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    setAl('al-at-import', `Imported ${data.imported}, skipped ${data.skipped} duplicates.${data.errors?.length ? ` (${data.errors.length} parse errors)` : ''}`, 'ok');
    fi.value = ''; $('at-import-filename').textContent = 'No file chosen'; $('at-import-btn').disabled = true;
  } catch (e) { setAl('al-at-import', e.message); }
}
async function loadTeam() {
  const el = $('team-body'); el.innerHTML = _spin('Loading…');
  try {
    const d = await req('GET', '/team/members'), members = d.members || d || [];
    if (!members.length) { el.innerHTML = '<div class="empty">No team members yet.</div>'; return; }
    el.innerHTML = tw('Members', `<table><thead><tr><th>Username</th><th>Role</th><th>Records</th><th>Net Lines Added</th><th>Joined</th></tr></thead><tbody>` + members.map(m => `<tr><td>${esc(m.username)}</td><td><span class="bdg${m.role === 'admin' ? ' adm' : ''}">${esc(m.role)}</span></td><td>${m.recordCount ?? '—'}</td><td>${m.netAddedLines ?? '—'}</td><td>${fd(m.joinedAtIso)}</td></tr>`).join('') + '</tbody></table>');
  } catch (e) { el.innerHTML = `<div class="al err">${esc(e.message)}</div>`; }
}
async function doInvite() {
  setAl('al-invite', '');
  const wsId = _user?.workspaceId; if (!wsId) { setAl('al-invite', 'Not logged in.'); return; }
  try {
    const data = await req('POST', '/auth/invite', {workspaceId: wsId, role: g('inv-r'), ttl_minutes: parseInt(g('inv-ttl') || '1440', 10), max_uses: parseInt(g('inv-uses') || '1', 10)});
    $('invite-link-url').value = `${window.location.origin}/invite-accept?token=${encodeURIComponent(data.token)}`;
    $('invite-link-result').hidden = false; setAl('al-invite', 'Link generated — share it with your engineer.', 'ok');
  } catch (e) { setAl('al-invite', e.message); }
}
function copyInviteLink() {const input = $('invite-link-url'); if (!input) return; navigator.clipboard?.writeText(input.value).then(() => setAl('al-invite', 'Link copied to clipboard.', 'ok')).catch(() => { input.select(); document.execCommand('copy'); setAl('al-invite', 'Link copied.', 'ok'); });}
function _applyTheme(dark) {
  _dark = dark;
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  if ($('theme-icon-sun')) $('theme-icon-sun').style.display = dark ? 'block' : 'none';
  if ($('theme-icon-moon')) $('theme-icon-moon').style.display = dark ? 'none' : 'block';
  try { localStorage.setItem('ll_theme', dark ? 'dark' : 'light'); } catch {}
  if (_tlChart) { _tlChart.destroy(); _tlChart = null; if (_lastDashData) buildTimeline(_lastDashData); }
  if (_riskTrendChart) { _riskTrendChart.destroy(); _riskTrendChart = null; loadRiskTrend(); }
  if (_modelUsageChart) { _modelUsageChart.destroy(); _modelUsageChart = null; loadModelUsage(); }
  if (_devChart) { _devChart.destroy(); _devChart = null; }
}
function toggleTheme() { _applyTheme(!_dark); }
async function checkMcp() {
  const dot = $('mcp-dot'), lbl = $('mcp-lbl'); if (!dot || !lbl) return;
  try { const d = await fetch('/health').then(r => r.json()); dot.className = 'dot ok'; lbl.textContent = `MCP ready (${d.productMode || 'plus'})`; }
  catch { dot.className = 'dot warn'; lbl.textContent = 'MCP'; }
}
const _mcpBackendUrl = () => window.location.origin || 'http://localhost:8787';
const _mcpScriptPath = () => '/absolute/path/to/lineagelens/lineagelens-mcp/lineagelens-mcp.py';
const _mcpStdSnippet = (u, p) => JSON.stringify({mcpServers: {lineagelens: {command: 'python', args: [p], env: {LINEAGELENS_BACKEND_URL: u, LINEAGELENS_ACCESS_TOKEN: 'YOUR_API_KEY_HERE'}}}}, null, 2);
const _mcpSnippetContinue = (u, p) => JSON.stringify({experimental: {modelContextProtocolServers: [{transport: {type: 'stdio', command: 'python', args: [p]}, env: {LINEAGELENS_BACKEND_URL: u, LINEAGELENS_ACCESS_TOKEN: 'YOUR_API_KEY_HERE'}}]}}, null, 2);
const _mcpSnippetClaude = _mcpStdSnippet, _mcpSnippetCursor = _mcpStdSnippet, _mcpSnippetWindsurf = _mcpStdSnippet;
function loadMcp() {
  const u = _mcpBackendUrl(), p = _mcpScriptPath();
  if ($('mcp-backend-url')) $('mcp-backend-url').value = u;
  for (const [id, txt] of [['mcp-snippet-claude', _mcpSnippetClaude(u, p)], ['mcp-snippet-cursor', _mcpSnippetCursor(u, p)], ['mcp-snippet-continue', _mcpSnippetContinue(u, p)], ['mcp-snippet-windsurf', _mcpSnippetWindsurf(u, p)]]) setMsg(id, txt);
}
function mcpShowConfig(which) {
  document.querySelectorAll('.mcp-config-tab').forEach(b => b.classList.toggle('on', b.dataset.mcp === which));
  document.querySelectorAll('.mcp-config-block').forEach(d => { d.style.display = d.id === `mcp-config-${which}` ? 'block' : 'none'; });
}
const mcpCopyBackendUrl = () => { const f = $('mcp-backend-url'); if (f && navigator.clipboard) navigator.clipboard.writeText(f.value).catch(() => {}); };
function mcpCopyActiveSnippet() {
  const which = document.querySelector('.mcp-config-tab.on')?.dataset.mcp || 'claude', pre = $(`mcp-snippet-${which}`), msg = $('mcp-copy-msg');
  if (!pre || !navigator.clipboard) return;
  navigator.clipboard.writeText(pre.textContent || '').then(() => { if (msg) { msg.textContent = `Copied ${which} config.`; setTimeout(() => { msg.textContent = ''; }, 1800); } }).catch(() => { if (msg) msg.textContent = 'Copy failed.'; });
}
async function loadTimeline() {
  const el = $('tl-body'); el.innerHTML = _spin('Loading…');
  try {
    const d = await req('POST', '/insights/dashboard', _dateRange('d-from', 'd-to'));
    _lastDashData = d; el.innerHTML = ''; buildTimeline(d);
  } catch (e) { el.innerHTML = `<div class="al err">${esc(e.message)}</div>`; }
}
function buildTimeline(d) {
  const el = $('tl-body'); if (!el) return;
  const trends = d.riskTrends || [], hotspots = d.hotspots || d.fileHotspots || [];
  el.innerHTML = `<div class="tl-chart-wrap"><canvas id="tl-chart"></canvas></div>`;
  if (hotspots.length) el.innerHTML += buildRiskHeatmap(hotspots);
  if (!trends.length) { $('tl-chart').parentElement.innerHTML = '<div class="empty">No trend data yet — capture more AI insertions and refresh.</div>'; return; }
  const c = _chartColors(), labels = trends.map(t => t.bucketLabel || '');
  const avgRisk = trends.map(t => { const v = t.avgRiskScore ?? t.avgRisk; return v == null ? null : (typeof v === 'number' && v <= 1 ? v * 100 : Number(v)); });
  if (_tlChart) _tlChart.destroy();
  _tlChart = new Chart($('tl-chart').getContext('2d'), {
    data: {labels, datasets: [
      {type: 'bar', label: 'AI Insertions', data: trends.map(t => t.recordCount || 0), backgroundColor: 'rgba(59,130,246,.5)', borderColor: '#3b82f6', borderWidth: 1, yAxisID: 'y'},
      {type: 'bar', label: 'High Risk', data: trends.map(t => t.highRiskCount || 0), backgroundColor: 'rgba(239,68,68,.45)', borderColor: '#ef4444', borderWidth: 1, yAxisID: 'y'},
      {type: 'line', label: 'Avg Risk %', data: avgRisk, borderColor: '#f59e0b', backgroundColor: 'transparent', borderWidth: 2, pointRadius: 3, tension: 0.3, yAxisID: 'y2'}
    ]},
    options: {
      responsive: true, interaction: {mode: 'index', intersect: false}, plugins: {legend: {labels: {color: c.text, font: {size: 12}}}},
      scales: {x: {ticks: {color: c.text}, grid: {color: c.grid}}, y: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.grid}, title: {display: true, text: 'Insertions', color: c.text}}, y2: {beginAtZero: true, max: 100, position: 'right', grid: {display: false}, ticks: {color: '#f59e0b', callback: v => v + '%'}, title: {display: true, text: 'Avg Risk %', color: '#f59e0b'}}}
    }
  });
}
function buildRiskHeatmap(hotspots) {
  const max = Math.max(...hotspots.map(f => f.recordCount || 0), 1);
  const rows = hotspots.slice(0, 20).map(f => {
    const w = Math.max(8, Math.round(f.recordCount / max * 100)), fp = f.filePath || f.fileName || '', risk = f.avgRiskScore ?? f.avgRisk ?? 0;
    const rn = typeof risk === 'number' && risk <= 1 ? risk : risk / 100, hue = Math.round((1 - Math.min(rn, 1)) * 120), alpha = 0.3 + rn * 0.5;
    const name = fp.split('/').pop() || fp || '?';
    return `<div class="hm-cell" style="width:${w}%;background:hsla(${hue},70%,50%,${alpha})" title="${esc(fp)} · ${f.recordCount} insertions · avg risk ${(rn * 100).toFixed(1)}%" role="button" tabindex="0" aria-label="File ${esc(fp)} with ${f.recordCount} insertions and avg risk ${(rn * 100).toFixed(1)}%" data-action="filter-file" data-file="${esc(fp)}"><span class="hm-name">${esc(name)}</span><span class="hm-cnt">${f.recordCount}</span></div>`;
  }).join('');
  return `<div class="twrap"><div class="thead-row"><span class="ttitle">File Risk Heatmap</span><span style="font-size:11px;color:var(--text2)">bar width = relative insertions · color = risk (red→green)</span></div><div style="padding:16px;display:flex;flex-direction:column;gap:5px">${rows}</div></div>`;
}
function filterByFile(fp) { $('s-file').value = fp; go('search'); doSearch(); }
async function loadGraph() {
  const el = $('graph-body'); el.innerHTML = _spin('Building graph…');
  try {
    const d = await req('POST', '/search', {workspaceId: _user?.workspaceId, limit: 100}), results = d.results || [];
    if (!results.length) { el.innerHTML = '<div class="empty">No records yet to graph.</div>'; return; }
    const gd = buildGraphData(results);
    el.innerHTML = `<div class="graph-info">${gd.nodes.length} files · ${gd.links.length} model-shared connections · click a node to search that file</div><canvas id="graph-canvas" aria-label="File lineage graph"></canvas>`;
    drawGraph(gd);
  } catch (e) { el.innerHTML = `<div class="al err">${esc(e.message)}</div>`; }
}
function buildGraphData(records) {
  const fileMap = {}, modelFiles = {}, levelRisk = {critical: 0.95, high: 0.7, medium: 0.45};
  for (const r of records) {
    const fp = r.filePath || 'unknown', lvl = ((r.record || {}).riskAssessment || {}).level || '', rv = levelRisk[lvl] ?? 0.15;
    if (!fileMap[fp]) fileMap[fp] = {id: fp, count: 0, risk: 0, model: r.model || ''};
    fileMap[fp].count++; fileMap[fp].risk = Math.max(fileMap[fp].risk, rv);
    (modelFiles[r.model || 'unknown'] ??= new Set()).add(fp);
  }
  const linkSet = new Set(), links = [];
  for (const files of Object.values(modelFiles)) {
    const arr = [...files];
    for (let i = 0; i < arr.length; i++) for (let j = i + 1; j < arr.length; j++) {
      const k = arr[i] < arr[j] ? `${arr[i]}||${arr[j]}` : `${arr[j]}||${arr[i]}`;
      if (!linkSet.has(k)) { linkSet.add(k); links.push({source: arr[i], target: arr[j]}); }
    }
  }
  return {nodes: Object.values(fileMap), links};
}
function drawGraph(data) {
  const canvas = $('graph-canvas'); if (!canvas) return;
  const W = canvas.clientWidth || 900, H = 500; canvas.width = W; canvas.height = H;
  const ctx = canvas.getContext('2d');
  const nodes = data.nodes.map(n => ({...n, x: W / 2 + (Math.random() - .5) * W * .55, y: H / 2 + (Math.random() - .5) * H * .55, vx: 0, vy: 0, r: Math.max(14, Math.min(36, 10 + n.count * 4))}));
  const byId = Object.fromEntries(nodes.map(n => [n.id, n])); let frame = 0;
  const tick = () => {
    if (frame++ > 200) return;
    for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {const a = nodes[i], b = nodes[j], dx = b.x - a.x, dy = b.y - a.y, d = Math.hypot(dx, dy) || 1, f = 2200 / (d * d); a.vx -= f * dx / d; a.vy -= f * dy / d; b.vx += f * dx / d; b.vy += f * dy / d;}
    for (const l of data.links) {const a = byId[l.source], b = byId[l.target]; if (!a || !b) continue; const dx = b.x - a.x, dy = b.y - a.y, d = Math.hypot(dx, dy) || 1, f = (d - 130) * 0.012; a.vx += f * dx / d; a.vy += f * dy / d; b.vx -= f * dx / d; b.vy -= f * dy / d;}
    for (const n of nodes) {n.vx = (n.vx + (W / 2 - n.x) * .003) * .82; n.vy = (n.vy + (H / 2 - n.y) * .003) * .82; n.x = Math.max(n.r, Math.min(W - n.r, n.x + n.vx)); n.y = Math.max(n.r, Math.min(H - n.r, n.y + n.vy));}
    ctx.clearRect(0, 0, W, H); ctx.strokeStyle = 'rgba(45,74,106,.5)'; ctx.lineWidth = 1;
    for (const l of data.links) { const a = byId[l.source], b = byId[l.target]; if (a && b) { ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke(); } }
    for (const n of nodes) {
      const hue = Math.round((1 - n.risk) * 120);
      ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
      ctx.fillStyle = `hsla(${hue},68%,48%,.85)`; ctx.fill();
      ctx.strokeStyle = `hsla(${hue},68%,70%,.9)`; ctx.lineWidth = 1.5; ctx.stroke();
      ctx.fillStyle = _dark ? '#e2e8f0' : '#1a202c'; ctx.font = `${Math.min(11, n.r * 0.75)}px sans-serif`;
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.fillText(n.id.split('/').pop().slice(0, 14), n.x, n.y);
    }
    requestAnimationFrame(tick);
  };
  tick();
  const findHit = e => { const r = canvas.getBoundingClientRect(); return nodes.find(n => Math.hypot(n.x - (e.clientX - r.left), n.y - (e.clientY - r.top)) <= n.r); };
  canvas.onclick = e => { const h = findHit(e); if (h) filterByFile(h.id); };
  canvas.onmousemove = e => { const h = findHit(e); canvas.style.cursor = h ? 'pointer' : 'default'; canvas.title = h ? `${h.id} · ${h.count} insertions · risk ${(h.risk * 100).toFixed(0)}%` : ''; };
}
const loadAlerts = () => pollAlerts();
function startAlertPoll() {if (_alertPoll) clearInterval(_alertPoll); _alertPoll = setInterval(async () => { await pollAlerts(); if ($('t-alerts').classList.contains('on')) clearAlertBadge(); }, 30000);}
function clearAlertBadge() { _alertCount = 0; const b = $('alert-badge'); if (b) { b.style.display = 'none'; b.textContent = ''; } }
async function pollAlerts() {
  const el = $('alert-feed'); if (!el) return;
  try {
    const d = await req('POST', '/search', {workspaceId: _user?.workspaceId, limit: 25}), results = d.results || [];
    const newOnes = results.filter(r => !_alertSeen.has(r.uuid)); results.forEach(r => _alertSeen.add(r.uuid));
    if (!results.length) { el.innerHTML = '<div class="empty">No captures yet. Start coding with AI to see the live feed here.</div>'; return; }
    if (newOnes.length > 0) {_alertCount += newOnes.length; if (!$('t-alerts').classList.contains('on') && $('alert-badge')) { $('alert-badge').textContent = _alertCount; $('alert-badge').style.display = 'inline-block'; }}
    el.innerHTML = results.map(r => {
      const isNew = newOnes.includes(r), lvl = ((r.record?.riskAssessment) || {}).level || '', snip = (r.snippet || '').replaceAll(/\s+/g, ' ').slice(0, 110);
      const tagHtml = (r.tags || []).length ? `<div class="tags-row" style="grid-column:2;grid-row:3">${r.tags.map(t => `<span class="tag-pill">${esc(t)}</span>`).join('')}</div>` : '';
      return `<div class="feed-item${isNew ? ' feed-new' : ''}"><div class="feed-time">${fd(r.timestampIso)}</div><div class="feed-main"><code>${esc(r.filePath || '—')}</code>${lvl ? `<span class="rsk ${esc(lvl.toLowerCase())}">${esc(lvl)}</span>` : ''}<span class="feed-model">${esc(r.model || '—')}</span></div>${snip ? `<div class="feed-snip">${esc(snip)}</div>` : ''}${tagHtml}<button class="s feed-view" data-action="open-rec" data-uuid="${esc(r.uuid || '')}">View</button></div>`;
    }).join('');
    setMsg('feed-status', `Last checked ${new Date().toLocaleTimeString(undefined, {timeStyle: 'short'})} · polling every 30s`);
  } catch {}
}
async function loadDeveloperActivity() {
  const body = {workspaceId: currentWorkspaceId(), dateFrom: $('dev-date-from')?.value || null, dateTo: $('dev-date-to')?.value || null};
  if ($('dev-table-body')) $('dev-table-body').innerHTML = _spin('Loading…');
  try { const data = await req('POST', '/analytics/developer-activity', body); renderDeveloperTable(data.results || []); renderDevChart(data.results || []); }
  catch { if ($('dev-table-body')) $('dev-table-body').innerHTML = '<p class="placeholder">Developer activity unavailable.</p>'; }
}
function renderDeveloperTable(devs) {
  const el = $('dev-table-body');
  if (!devs.length) { el.innerHTML = '<p class="placeholder">No developer activity found.</p>'; return; }
  el.innerHTML = `<div class="twrap"><table class="data-table"><thead><tr><th>Developer</th><th>Records</th><th>Avg Risk</th><th>Models</th><th>Tokens</th><th>Cost</th><th>Last Active</th></tr></thead><tbody>${devs.map(d => `<tr><td>${esc(d.username || d.userId || '—')}</td><td>${d.recordCount ?? '—'}</td><td>${riskBadge(Math.round(d.avgRiskScore ?? d.avgRisk ?? 0))}</td><td>${d.modelCount ?? '—'}</td><td>${(d.totalTokens || 0).toLocaleString()}</td><td>$${(d.totalCostUsd || 0).toFixed(4)}</td><td>${d.lastActive ? new Date(d.lastActive).toLocaleDateString() : '—'}</td></tr>`).join('')}</tbody></table></div>`;
}
function renderDevChart(devs) {
  const canvas = $('devActivityChart'); if (!canvas || !window.Chart) return;
  if (_devChart) { _devChart.destroy(); _devChart = null; }
  if (!devs.length) return;
  const c = _chartColors();
  _devChart = new Chart(canvas.getContext('2d'), {
    type: 'bar',
    data: {labels: devs.slice(0, 10).map(d => d.username || d.userId || 'unknown'), datasets: [{label: 'AI Records', data: devs.slice(0, 10).map(d => d.recordCount || 0), backgroundColor: 'rgba(59,130,246,.55)', borderColor: '#3b82f6', borderWidth: 1}]},
    options: {responsive: true, plugins: {legend: {display: false}}, scales: {x: {ticks: {color: c.text}, grid: {color: c.grid}}, y: {beginAtZero: true, ticks: {color: c.text}, grid: {color: c.grid}}}}
  });
}
async function loadReviews() {
  const sf = $('review-status-filter')?.value || '', el = $('reviews-body');
  if (el) el.innerHTML = _spin('Loading…');
  try { const data = await req('GET', sf ? `/reviews?review_status=${encodeURIComponent(sf)}` : '/reviews'); renderReviews(data.results || []); }
  catch { if (el) el.innerHTML = '<p class="placeholder">Review queue unavailable.</p>'; }
}
function renderReviews(items) {
  const el = $('reviews-body');
  if (!items.length) { el.innerHTML = '<p class="placeholder">No reviews found.</p>'; return; }
  el.innerHTML = `<div class="twrap"><table class="data-table"><thead><tr><th>Record UUID</th><th>Status</th><th>Assigned To</th><th>Notes</th><th>Created</th><th>Actions</th></tr></thead><tbody>${items.map(i => `<tr><td><code style="font-size:11px">${esc(i.recordUuid || '')}</code></td><td><span class="badge badge-${esc(i.status || '')}">${esc(i.status || '')}</span></td><td>${esc(i.assignedTo || '—')}</td><td>${esc(i.notes || '—')}</td><td>${i.createdAt ? new Date(i.createdAt).toLocaleDateString() : '—'}</td><td style="white-space:nowrap"><button class="btn-sm" data-action="review-approve" data-id="${esc(i.id || '')}">✓ Approve</button> <button class="btn-sm btn-danger" data-action="review-reject" data-id="${esc(i.id || '')}">✗ Reject</button></td></tr>`).join('')}</tbody></table></div>`;
}
async function updateReview(reviewId, newStatus) {
  try { await req('PATCH', `/reviews/${encodeURIComponent(reviewId)}`, {status: newStatus}); loadReviews(); } catch (e) { alert('Failed to update review: ' + (e.message || e)); }
}
async function _loadAdminCards(path, elId, adminLabel, renderFn) {
  try { const data = await req('GET', path); renderFn(data.results || []); }
  catch (e) {
    const el = $(elId), forb = (e.message || '').includes('403') || (e.message || '').toLowerCase().includes('forbidden');
    if (el) el.innerHTML = `<p class="placeholder">${esc(forb ? `${adminLabel} unavailable (admin only).` : `Failed to load ${adminLabel.toLowerCase()}: ` + (e.message || 'unknown error'))}</p>`;
  }
}
const loadPolicies = () => _loadAdminCards('/policies', 'policy-list-body', 'Policies', renderPolicies);
function renderPolicies(policies) {
  const el = $('policy-list-body'); if (!el) return;
  el.innerHTML = !policies.length ? '<p class="placeholder">No policies configured.</p>' : policies.map(p => `<div class="policy-card"><span class="policy-name">${esc(p.name || '')}</span><span class="badge">${esc(p.policyType || '')}</span><span class="badge badge-${esc(p.action || '')}">${esc(p.action || '')}</span><span class="${p.enabled ? 'text-success' : 'text-muted'}">${p.enabled ? 'enabled' : 'disabled'}</span><button class="btn-sm btn-danger" data-action="delete-policy" data-id="${esc(p.id || '')}">Delete</button></div>`).join('');
}
const showCreatePolicyForm = () => { $('create-policy-form').hidden = false; };
async function createPolicy() {
  const t = $('new-policy-config').value.trim(); let config = {};
  try { config = t ? JSON.parse(t) : {}; } catch { alert('Invalid JSON in config.'); return; }
  try { await req('POST', '/policies', {workspaceId: currentWorkspaceId(), name: g('new-policy-name').trim(), policyType: g('new-policy-type'), action: g('new-policy-action'), config}); $('create-policy-form').hidden = true; loadPolicies(); }
  catch (e) { alert('Failed to create policy: ' + (e.message || e)); }
}
async function deletePolicy(id) {
  if (!confirm('Delete this policy?')) return;
  try { await req('DELETE', `/policies/${encodeURIComponent(id)}`); loadPolicies(); } catch (e) { alert('Failed: ' + (e.message || e)); }
}
const loadAlertConfigs = () => _loadAdminCards('/alert-configs', 'alert-config-list', 'Alert configs', renderAlertConfigs);
function renderAlertConfigs(configs) {
  const el = $('alert-config-list'); if (!el) return;
  el.innerHTML = !configs.length ? '<p class="placeholder">No alert channels configured.</p>' : configs.map(c => `<div class="policy-card"><span class="policy-name">${esc(c.name || '')}</span><span class="badge">${esc(c.channel || '')}</span><span class="text-muted">${(c.triggerOn || []).map(esc).join(', ')}</span><span class="${c.enabled ? 'text-success' : 'text-muted'}">${c.enabled ? 'enabled' : 'disabled'}</span><button class="btn-sm btn-danger" data-action="delete-alert-config" data-id="${esc(c.id || '')}">Delete</button></div>`).join('');
}
const showCreateAlertForm = () => { $('create-alert-form').hidden = false; };
function updateAlertChannelHint() {
  const hints = {slack: 'Paste your Slack incoming webhook URL: {"webhook_url": "https://hooks.slack.com/..."}', teams: 'Paste your Teams webhook URL: {"webhook_url": "https://outlook.office.com/webhook/..."}', email: 'Provide SMTP config: {"smtp_host": "smtp.gmail.com", "smtp_port": 587, "from_addr": "...", "recipients": ["..."]}', webhook: 'Any HTTPS URL accepting POST: {"webhook_url": "https://..."}'};
  setMsg('alert-channel-hint', hints[$('new-alert-channel')?.value] || '');
}
async function createAlertConfig() {
  const t = $('new-alert-config').value.trim(); let config = {};
  try { config = t ? JSON.parse(t) : {}; } catch { alert('Invalid JSON.'); return; }
  const triggerOn = g('new-alert-triggers').split(',').map(x => x.trim()).filter(Boolean);
  try { await req('POST', '/alert-configs', {workspaceId: currentWorkspaceId(), name: g('new-alert-name').trim(), channel: g('new-alert-channel'), config, triggerOn}); $('create-alert-form').hidden = true; loadAlertConfigs(); }
  catch (e) { alert('Failed: ' + (e.message || e)); }
}
async function deleteAlertConfig(id) {
  if (!confirm('Delete this alert channel?')) return;
  try { await req('DELETE', `/alert-configs/${encodeURIComponent(id)}`); loadAlertConfigs(); } catch (e) { alert('Failed: ' + (e.message || e)); }
}
async function startAsyncExport() {
  const format = $('async-export-format')?.value || 'json', limit = Number.parseInt($('async-export-limit')?.value || '1000', 10);
  try {
    const data = await req('POST', '/export/async', {workspaceId: currentWorkspaceId(), format, limit});
    if (!data.jobId) { alert('Export started but no job ID returned.'); return; }
    _asyncJobId = data.jobId; $('async-export-status').hidden = false; $('async-job-id').textContent = _asyncJobId || '—';
    $('async-job-status').textContent = data.status || 'queued'; $('async-download-btn').hidden = true; _pollAsyncExport();
  } catch (e) { alert('Failed to start export: ' + (e.message || e)); }
}
function _pollAsyncExport() {
  if (_asyncPollTimer) clearInterval(_asyncPollTimer);
  _asyncPollTimer = setInterval(async () => {
    if (!_asyncJobId) { clearInterval(_asyncPollTimer); return; }
    try {
      const d = await req('GET', `/export/jobs/${encodeURIComponent(_asyncJobId)}`);
      $('async-job-status').textContent = d.status || '—';
      if (d.status === 'done') { clearInterval(_asyncPollTimer); $('async-download-btn').hidden = false; }
      else if (d.status === 'failed') { clearInterval(_asyncPollTimer); $('async-job-status').textContent = 'Failed: ' + (d.error || 'unknown error'); }
    } catch (e) { clearInterval(_asyncPollTimer); $('async-job-status').textContent = 'Error: ' + (e.message || 'network error'); }
  }, 2000);
}
async function downloadAsyncExport() {
  if (!_asyncJobId) return;
  try {
    const res = await fetch(`/export/jobs/${encodeURIComponent(_asyncJobId)}/download`, {headers: {Authorization: `Bearer ${_tok}`}});
    if (!res.ok) { const d = await res.json().catch(() => ({})); alert('Download failed: ' + (d.detail || `HTTP ${res.status}`)); return; }
    const fnMatch = (res.headers.get('Content-Disposition') || '').match(/filename="?([^"]+)"?/);
    _triggerDownload(await res.blob(), fnMatch ? fnMatch[1] : 'export');
  } catch (e) { alert('Download failed: ' + (e.message || e)); }
}
async function loadGithubConfig() {
  try {
    const d = await req('GET', '/github/config');
    $('gh-threshold').value = d.risk_threshold ?? 70; $('gh-block').checked = d.block_on_high_risk ?? true; $('gh-repos').value = (d.allowed_repos || []).join('\n');
  } catch (e) { if (!(e.message || '').includes('404')) setMsg('gh-msg', 'Failed to load config: ' + (e.message || 'unknown error'), 'var(--err)'); }
}
async function saveGithubConfig() {
  const repos = g('gh-repos').split('\n').map(s => s.trim()).filter(Boolean);
  try { await req('PUT', '/github/config', {risk_threshold: Number.parseInt(g('gh-threshold'), 10), block_on_high_risk: $('gh-block').checked, allowed_repos: repos}); setMsg('gh-msg', 'Configuration saved.', 'var(--ok)'); }
  catch (e) { setMsg('gh-msg', e.message || 'Save failed.', 'var(--err)'); }
}
async function loadQuality() {
  const uuid = g('q-uuid').trim(); if (!uuid) return;
  const out = $('q-result'); out.innerHTML = _spin('Analyzing…');
  try {
    const d = await req('GET', `/quality/${encodeURIComponent(uuid)}`), m = d.metrics || d;
    out.innerHTML = `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:10px;margin-top:6px">${metricCard('Lines', m.totalLines)}${metricCard('Code Lines', m.codeLines)}${metricCard('Comment %', ((m.commentRatio || 0) * 100).toFixed(1) + '%')}${metricCard('Functions', m.functionCount)}${metricCard('Classes', m.classCount)}${metricCard('Cyclomatic', m.cyclomaticComplexity)}${metricCard('Maintainability', m.maintainabilityScore + '/100')}${metricCard('Language', m.language)}</div>`;
  } catch (e) { out.innerHTML = `<span style="color:var(--err)">${esc(e.message || 'Error')}</span>`; }
}
async function loadQualityBatch() {
  const uuids = g('q-batch').split('\n').map(s => s.trim()).filter(Boolean); if (!uuids.length) return;
  const out = $('q-batch-result'); out.innerHTML = _spin('Analyzing…');
  try {
    const d = await req('POST', '/quality/batch', {record_ids: uuids}), s = d.summary;
    out.innerHTML = `<div class="card"><b>Summary</b><br>Avg Cyclomatic: ${s.avgCyclomaticComplexity} &nbsp;|&nbsp; Avg Maintainability: ${s.avgMaintainabilityScore} &nbsp;|&nbsp; Total Code Lines: ${s.totalCodeLines} &nbsp;|&nbsp; High Complexity: ${s.highComplexityCount} &nbsp;|&nbsp; Low Maintainability: ${s.lowMaintainabilityCount}</div><table class="tbl" style="margin-top:10px"><thead><tr><th>UUID</th><th>Lang</th><th>Lines</th><th>Cyclomatic</th><th>Maintain.</th></tr></thead><tbody>${d.results.map(r => `<tr><td style="font-family:monospace;font-size:11px">${esc(String(r.record_id || '').slice(0, 8))}…</td><td>${esc(r.metrics?.language || '-')}</td><td>${esc(r.metrics?.codeLines ?? '-')}</td><td>${esc(r.metrics?.cyclomaticComplexity ?? '-')}</td><td>${esc(r.metrics?.maintainabilityScore ?? '-')}</td></tr>`).join('')}</tbody></table>`;
  } catch (e) { out.innerHTML = `<span style="color:var(--err)">${esc(e.message || 'Error')}</span>`; }
}
async function loadDigests() {
  const out = $('digests-body');
  try {
    const d = await req('GET', '/scheduled-reports'), items = d.results || (Array.isArray(d) ? d : []);
    if (!items.length) { out.innerHTML = '<p style="color:var(--muted)">No digests configured.</p>'; return; }
    out.innerHTML = `<table class="tbl"><thead><tr><th>Name</th><th>Type</th><th>Frequency</th><th>Recipients</th><th>Enabled</th><th></th></tr></thead><tbody>${items.map(r => `<tr><td>${esc(r.name)}</td><td>${esc(r.report_type)}</td><td>${esc(r.frequency)}</td><td>${(r.recipients || []).map(esc).join(', ')}</td><td>${r.enabled ? 'Yes' : 'No'}</td><td><button class="btn-sm" data-action="run-digest" data-id="${esc(r.id)}">Run now</button></td></tr>`).join('')}</tbody></table>`;
  } catch (e) { out.innerHTML = `<span style="color:var(--err)">${esc(e.message || 'Error')}</span>`; }
}
const showCreateDigest = () => { const el = $('digests-create'); el.style.display = el.style.display === 'none' ? 'block' : 'none'; };
async function createDigest() {
  const name = g('dig-name').trim(), recipients = g('dig-recipients').split(',').map(s => s.trim()).filter(Boolean);
  if (!name) { setMsg('dig-msg', 'Name is required.', 'var(--err)'); return; }
  try {await req('POST', '/scheduled-reports', {name, report_type: g('dig-type'), frequency: g('dig-freq'), recipients, enabled: true}); setMsg('dig-msg', 'Digest created.', 'var(--ok)'); $('digests-create').style.display = 'none'; loadDigests();} catch (e) { setMsg('dig-msg', e.message || 'Create failed.', 'var(--err)'); }
}
async function runDigest(id) { try { await req('POST', `/scheduled-reports/${id}/run`); alert('Digest dispatched.'); } catch (e) { alert(e.message || 'Failed to run digest.'); } }
async function loadSsoProviders() {
  const out = $('sso-body');
  try {
    const d = await req('GET', '/auth/sso/providers');
    if (!d.length) { out.innerHTML = '<p style="color:var(--muted)">No SSO providers configured.</p>'; return; }
    out.innerHTML = `<table class="tbl"><thead><tr><th>Name</th><th>Issuer</th><th>Client ID</th><th>Enabled</th><th></th></tr></thead><tbody>${d.map(p => `<tr><td>${esc(p.name)}</td><td>${esc(p.issuer)}</td><td><code style="font-size:11px">${esc(p.client_id)}</code></td><td>${p.enabled ? 'Yes' : 'No'}</td><td><button class="btn-sm btn-danger" data-action="delete-sso" data-id="${esc(p.id)}">Delete</button></td></tr>`).join('')}</tbody></table>`;
  } catch (e) { out.innerHTML = `<span style="color:var(--err)">${esc(e.message || 'Error')}</span>`; }
}
const showCreateSso = () => { const el = $('sso-create'); el.style.display = el.style.display === 'none' ? 'block' : 'none'; };
async function createSsoProvider() {
  const name = g('sso-name').trim(), issuer = g('sso-issuer').trim(), client_id = g('sso-client-id').trim(), client_secret = g('sso-client-secret').trim();
  if (!name || !issuer || !client_id || !client_secret) { setMsg('sso-msg', 'All fields are required.', 'var(--err)'); return; }
  try {await req('POST', '/auth/sso/providers', {name, issuer, client_id, client_secret, scopes: ['openid', 'email', 'profile'], enabled: true}); setMsg('sso-msg', 'Provider added.', 'var(--ok)'); $('sso-create').style.display = 'none'; loadSsoProviders();} catch (e) { setMsg('sso-msg', e.message || 'Failed to add.', 'var(--err)'); }
}
async function deleteSsoProvider(id) {
  if (!confirm('Delete this SSO provider?')) return;
  try { await req('DELETE', `/auth/sso/providers/${id}`); loadSsoProviders(); } catch (e) { alert(e.message || 'Delete failed.'); }
}
const _PROVIDER_LABELS = {anthropic: 'Anthropic (Claude Code)', openai: 'OpenAI (Codex CLI)', gemini: 'Google (Gemini CLI)'};
const _PROVIDER_ICONS = {anthropic: '🟣', openai: '🟢', gemini: '🔵'};
async function loadRouting() {
  const out = $('routing-body');
  try {
    const [polRes, defRes] = await Promise.all([req('GET', '/policies/routing').catch(() => ({results: [], count: 0})), req('GET', '/policies/routing/defaults').catch(() => ({defaults: {}}))]);
    const existing = Object.fromEntries((polRes.results || []).map(p => [p.provider, p])), defaults = defRes.defaults || {}, wsId = _user?.workspace_id || '';
    const inpS = 'padding:5px 8px;font-size:13px;background:var(--bg);border:1px solid var(--border);border-radius:4px;color:var(--text)';
    out.innerHTML = '<div style="display:flex;flex-direction:column;gap:16px;max-width:560px">' + ['anthropic', 'openai', 'gemini'].map(prov => {
      const pol = existing[prov], def = defaults[prov] || {}, enabled = pol?.enabled ?? false, m = pol?.mappings || {};
      const row = (tier, lbl) => `<label style="color:var(--text2)">${lbl}</label><input id="rm-${tier}-${prov}" type="text" value="${esc(m[tier] || def[tier] || '')}" placeholder="${esc(def[tier] || '')}" style="${inpS}">`;
      return `<div class="card" id="rc-${prov}" style="padding:18px 20px"><div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px"><div style="font-size:14px;font-weight:600">${_PROVIDER_ICONS[prov]} ${esc(_PROVIDER_LABELS[prov] || prov)}</div><span id="rs-badge-${prov}" style="font-size:12px;font-weight:600;color:${enabled ? 'var(--ok)' : 'var(--text2)'}">${enabled ? 'Enabled' : 'Disabled'}</span></div><div style="display:grid;grid-template-columns:80px 1fr;gap:6px 12px;align-items:center;margin-bottom:14px;font-size:13px">${row('simple', 'Simple')}${row('standard', 'Standard')}${row('complex', 'Complex')}</div><div style="display:flex;gap:8px;align-items:center"><button class="p" data-action="routing-enable" data-provider="${prov}" data-workspace="${esc(wsId)}">Enable</button><button class="s" data-action="routing-disable" data-provider="${prov}" data-workspace="${esc(wsId)}">Disable</button><span id="rs-msg-${prov}" style="font-size:12px;margin-left:4px"></span></div></div>`;
    }).join('') + '</div>';
  } catch (e) { out.innerHTML = `<div class="al err">Failed to load routing policies: ${esc(e.message || 'Server error')}</div>`; }
}
async function saveRoutingPolicy(provider, workspaceId, enable) {
  const mappings = {};
  for (const t of ['simple', 'standard', 'complex']) { const v = g(`rm-${t}-${provider}`).trim(); if (v) mappings[t] = v; }
  try {
    setMsg(`rs-msg-${provider}`, 'Saving…', 'var(--text2)');
    await req('PUT', '/policies/routing', {workspaceId, provider, mappings, enabled: enable});
    setMsg(`rs-msg-${provider}`, enable ? 'Enabled ✓' : 'Disabled', enable ? 'var(--ok)' : 'var(--text2)');
    setMsg(`rs-badge-${provider}`, enable ? 'Enabled' : 'Disabled', enable ? 'var(--ok)' : 'var(--text2)');
  } catch (e) { setMsg(`rs-msg-${provider}`, e.message || 'Save failed', 'var(--err)'); }
}
async function loadWorkspace() {
  const out = $('workspace-body'), inpS = 'display:block;margin-top:4px;width:100%;padding:7px 10px;font-size:13px;box-sizing:border-box';
  try {
    const d = await req('GET', '/workspaces');
    out.innerHTML = `<div class="card" style="max-width:480px"><h4 style="margin:0 0 14px">Current Workspace</h4><div style="margin-bottom:8px;font-size:13px"><b>ID:</b> <code>${esc(d.id || _user?.workspace_id || '—')}</code></div><div style="margin-bottom:14px;font-size:13px"><b>Name:</b> ${esc(d.name || '—')}</div><label style="display:block;margin-bottom:8px;font-size:13px">Workspace Name<input id="ws-name" type="text" value="${esc(d.name || '')}" style="${inpS}"></label><button class="p" data-action="save-workspace-name" data-ws-id="${esc(d.id || '')}">Update Name</button><div id="ws-msg" style="margin-top:10px;font-size:13px"></div></div>`;
  } catch (e) {
    if (e.message?.includes('404')) {
      out.innerHTML = `<div class="card" style="max-width:480px"><h4 style="margin:0 0 14px">Create Workspace</h4><label style="display:block;margin-bottom:8px;font-size:13px">Workspace ID (slug)<input id="ws-new-id" type="text" placeholder="my-org" value="${esc(_user?.workspace_id || '')}" style="${inpS}"></label><label style="display:block;margin-bottom:14px;font-size:13px">Display Name<input id="ws-new-name" type="text" placeholder="My Organisation" style="${inpS}"></label><button class="p" data-action="create-workspace">Create Workspace</button><div id="ws-msg" style="margin-top:10px;font-size:13px"></div></div>`;
    } else out.innerHTML = `<div class="al err">Failed to load workspace: ${esc(e.message || 'Server error')}</div>`;
  }
}
async function saveWorkspaceName(id) {
  try { await req('PATCH', `/workspaces/${encodeURIComponent(id)}`, {name: g('ws-name').trim()}); setMsg('ws-msg', 'Name updated.', 'var(--ok)'); }
  catch (e) { setMsg('ws-msg', e.message || 'Update failed.', 'var(--err)'); }
}
async function createWorkspace() {
  const id = g('ws-new-id').trim(), name = g('ws-new-name').trim();
  if (!id || !name) { setMsg('ws-msg', 'Workspace ID and name are required.', 'var(--err)'); return; }
  try { await req('POST', '/workspaces', {id, name}); setMsg('ws-msg', 'Workspace created.', 'var(--ok)'); loadWorkspace(); }
  catch (e) { setMsg('ws-msg', e.message || 'Create failed.', 'var(--err)'); }
}
async function changePassword() {
  const cur = g('pw-current'), nw = g('pw-new'), cf = g('pw-confirm');
  if (!cur || !nw) { setMsg('pw-msg', 'Current and new password are required.', 'var(--err)'); return; }
  if (nw !== cf) { setMsg('pw-msg', 'New passwords do not match.', 'var(--err)'); return; }
  try {
    const d = await req('POST', '/auth/change-password', {currentPassword: cur, newPassword: nw});
    if (d?.accessToken) setTok(d.accessToken, d.refreshToken, d.expiresInSeconds);
    for (const id of ['pw-current', 'pw-new', 'pw-confirm']) $(id).value = '';
    setMsg('pw-msg', 'Password updated.', 'var(--ok)');
  } catch (e) { setMsg('pw-msg', e.message || 'Update failed.', 'var(--err)'); }
}
async function loadRetention() {
  const out = $('retention-body'), inpS = 'display:block;margin-top:4px;width:100%;padding:7px 10px;font-size:13px;box-sizing:border-box';
  try {
    const d = await req('GET', '/retention');
    out.innerHTML = `<div class="card" style="max-width:480px"><label style="margin-bottom:12px;font-size:13px;display:flex;align-items:center;gap:8px"><input id="ret-enabled" type="checkbox" ${d.enabled ? 'checked' : ''} style="width:auto;margin:0"><span>Enable automatic retention &amp; redaction</span></label><label style="display:block;margin-bottom:10px;font-size:13px">Retain records for (days)<input id="ret-retain" type="number" min="1" max="3650" value="${esc(String(d.retain_days ?? 365))}" style="${inpS}"></label><label style="display:block;margin-bottom:14px;font-size:13px">Redact prompt contents after (days, optional)<input id="ret-redact" type="number" min="1" max="3650" value="${esc(String(d.redact_after_days ?? ''))}" placeholder="leave blank to disable redaction" style="${inpS}"></label><p style="font-size:12px;color:var(--text2);margin:0 0 14px">Redaction must happen before purge — keep this smaller than the retain window.</p><button class="p" data-action="save-retention">Save Policy</button><button class="s" data-action="run-retention" style="margin-left:8px">Run Cleanup Now</button><div id="ret-msg" style="margin-top:10px;font-size:13px" role="status" aria-live="polite"></div></div>`;
  } catch (e) {
    const forb = (e.message || '').includes('403') || (e.message || '').toLowerCase().includes('forbidden');
    out.innerHTML = `<div class="al err">${forb ? 'Retention settings are admin only.' : 'Failed to load retention policy: ' + esc(e.message || 'Server error')}</div>`;
  }
}
async function saveRetention() {
  const retain = parseInt(g('ret-retain'), 10), redactRaw = g('ret-redact');
  if (!retain || retain < 1) { setMsg('ret-msg', 'Retain days must be at least 1.', 'var(--err)'); return; }
  const body = {retain_days: retain, enabled: $('ret-enabled').checked};
  if (redactRaw) body.redact_after_days = parseInt(redactRaw, 10);
  try { await req('PUT', '/retention', body); setMsg('ret-msg', 'Retention policy saved.', 'var(--ok)'); }
  catch (e) { setMsg('ret-msg', e.message || 'Save failed.', 'var(--err)'); }
}
async function runRetention() {
  if (!confirm('Run retention cleanup now? This permanently redacts/purges records past their window.')) return;
  setMsg('ret-msg', 'Running cleanup…', 'var(--text2)');
  try { const d = await req('POST', '/retention/run', {}); setMsg('ret-msg', `Cleanup complete: ${d.redacted ?? 0} redacted, ${d.deleted ?? 0} purged.`, 'var(--ok)'); }
  catch (e) { setMsg('ret-msg', e.message || 'Cleanup failed.', 'var(--err)'); }
}
const _ACTIONS = {
  'open-rec': t => openRec(t.dataset.uuid),
  'open-rec-tab': t => openRecTab(t.dataset.uuid),
  'explain-rec': t => doExplain(t.dataset.uuid),
  'export-aibom': () => exportAiBom(),
  'filter-file': t => filterByFile(t.dataset.file),
  'review-approve': t => updateReview(t.dataset.id, 'approved'),
  'review-reject': t => updateReview(t.dataset.id, 'rejected'),
  'delete-policy': t => deletePolicy(t.dataset.id),
  'delete-alert-config': t => deleteAlertConfig(t.dataset.id),
  'run-digest': t => runDigest(t.dataset.id),
  'delete-sso': t => deleteSsoProvider(t.dataset.id),
  'routing-enable': t => saveRoutingPolicy(t.dataset.provider, t.dataset.workspace, true),
  'routing-disable': t => saveRoutingPolicy(t.dataset.provider, t.dataset.workspace, false),
  'save-workspace-name': t => saveWorkspaceName(t.dataset.wsId),
  'create-workspace': () => createWorkspace(),
  'change-password': () => changePassword(),
  'save-retention': () => saveRetention(),
  'run-retention': () => runRetention(),
  'go-quality-llm': () => { go('quality'); setTimeout(() => { for (const id of ['llm-banner', 'llm-setup-card']) if ($(id)) $(id).style.display = 'block'; }, 100); }
};
document.addEventListener('click', e => {if (e.target === $('rec-modal')) { closeModal(); return; } const target = e.target.closest('[data-action]'); if (target) _ACTIONS[target.dataset.action]?.(target);});
document.addEventListener('keydown', e => {if (e.key !== 'Enter' && e.key !== ' ') return; const target = e.target.closest('[data-action]'); if (target && target.tagName !== 'BUTTON') { e.preventDefault(); target.click(); }});
function _wireStaticHandlers() {
  const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
  const closeDrawer = () => {const sb = $('sidebar'), ov = $('drawer-overlay'), mb = $('menu-btn'); if (sb) sb.classList.remove('drawer-open'); if (ov) ov.classList.remove('visible'); if (mb) mb.setAttribute('aria-expanded', 'false');};
  for (const [id, ev, fn] of [
    ['btn-login', 'click', doLogin], ['l-pass', 'keydown', e => e.key === 'Enter' && doLogin()],
    ['btn-register', 'click', doRegister], ['r-pass', 'keydown', e => e.key === 'Enter' && doRegister()],
    ['btn-show-reg', 'click', showReg], ['btn-show-login', 'click', showLogin], ['logout-btn', 'click', doLogout],
    ['theme-btn', 'click', toggleTheme], ['btn-modal-close', 'click', closeModal],
    ['sidebar-toggle', 'click', () => $('v-app').classList.toggle('sidebar-collapsed')],
    ['menu-btn', 'click', () => { const isOpen = $('sidebar').classList.toggle('drawer-open'); $('drawer-overlay')?.classList.toggle('visible', isOpen); $('menu-btn').setAttribute('aria-expanded', String(isOpen)); }],
    ['drawer-overlay', 'click', closeDrawer], ['btn-dash-refresh', 'click', loadDash],
    ['btn-search', 'click', doSearch], ['s-kw', 'keydown', e => e.key === 'Enter' && doSearch()],
    ['btn-adv-apply', 'click', applyAdvancedFilters], ['btn-adv-clear', 'click', clearAdvancedFilters],
    ['prevPage', 'click', () => changePage(-1)], ['nextPage', 'click', () => changePage(1)], ['pageSize', 'change', changePageSize],
    ['btn-load-rec', 'click', loadRec], ['rec-uuid', 'keydown', e => e.key === 'Enter' && loadRec()],
    ['btn-tl-refresh', 'click', loadTimeline], ['btn-graph-refresh', 'click', loadGraph], ['btn-alerts-refresh', 'click', pollAlerts],
    ['btn-export-csv', 'click', doExport], ['btn-start-async-export', 'click', startAsyncExport], ['async-download-btn', 'click', downloadAsyncExport],
    ['btn-at-export', 'click', doAgentTraceExport], ['at-import-file', 'change', function() { onImportFileChange(this); }], ['at-import-btn', 'click', doAgentTraceImport],
    ['btn-invite', 'click', doInvite], ['btn-copy-invite', 'click', copyInviteLink],
    ['btn-new-policy', 'click', showCreatePolicyForm], ['btn-create-policy', 'click', createPolicy], ['btn-cancel-policy', 'click', () => { $('create-policy-form').hidden = true; }],
    ['btn-new-alert-channel', 'click', showCreateAlertForm], ['btn-create-alert', 'click', createAlertConfig], ['btn-cancel-alert', 'click', () => { $('create-alert-form').hidden = true; }],
    ['new-alert-channel', 'change', updateAlertChannelHint], ['btn-dev-refresh', 'click', loadDeveloperActivity],
    ['review-status-filter', 'change', loadReviews], ['btn-reviews-refresh', 'click', loadReviews],
    ['btn-save-github', 'click', saveGithubConfig], ['btn-mcp-copy-url', 'click', mcpCopyBackendUrl], ['btn-mcp-copy-snippet', 'click', mcpCopyActiveSnippet],
    ['btn-show-llm-setup', 'click', () => { if ($('llm-setup-card')) $('llm-setup-card').style.display = 'block'; if ($('llm-banner')) $('llm-banner').style.display = 'none'; }],
    ['btn-save-llm', 'click', saveLlmKey], ['btn-cancel-llm', 'click', () => { $('llm-setup-card').style.display = 'none'; }],
    ['btn-quality-analyze', 'click', loadQuality], ['btn-quality-batch', 'click', loadQualityBatch],
    ['btn-new-digest', 'click', showCreateDigest], ['btn-create-digest', 'click', createDigest], ['btn-cancel-digest', 'click', () => { $('digests-create').style.display = 'none'; }],
    ['btn-add-sso', 'click', showCreateSso], ['btn-create-sso', 'click', createSsoProvider], ['btn-cancel-sso', 'click', () => { $('sso-create').style.display = 'none'; }]
  ]) on(id, ev, fn);
  document.querySelector('#rec-modal .modal')?.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });
  document.querySelectorAll('.nav-item[data-t]').forEach(btn => btn.addEventListener('click', () => {const name = btn.dataset.t, required = btn.dataset.requires; if (required && !hasTierAccess(required)) { showUpgradePanel(name, required); return; } go(name); closeDrawer();}));
  document.querySelectorAll('.mcp-config-tab').forEach(b => b.addEventListener('click', () => mcpShowConfig(b.dataset.mcp)));
}
document.addEventListener('DOMContentLoaded', () => {try {const saved = localStorage.getItem('ll_theme'); _applyTheme(saved ? saved === 'dark' : window.matchMedia('(prefers-color-scheme: dark)').matches);} catch { _applyTheme(true); } _wireStaticHandlers();});
(async function boot() {
  try {const m = (window.location.hash || '').match(/[#&]ws=([^&]+)/); if (m?.[1] && $('l-ws') && !$('l-ws').value) $('l-ws').value = decodeURIComponent(m[1]);} catch {}
  const access = sessionStorage.getItem('ll_access'), refresh = sessionStorage.getItem('ll_refresh');
  if (access && refresh) {
    try {
      const res = await fetch('/auth/me', {headers: {Authorization: `Bearer ${access}`}});
      if (res.ok) {
        sessionStorage.removeItem('ll_access'); sessionStorage.removeItem('ll_refresh'); sessionStorage.removeItem('ll_workspace');
        const user = await res.json();
        _tok = access; _ref = refresh;
        _user = {username: user.username, role: user.role, workspace_id: user.workspaceId};
        await _loadHealthFlags();
        _setupAuthenticatedUI();
        return;
      } else if (res.status === 401 || res.status === 403) {
        sessionStorage.removeItem('ll_access'); sessionStorage.removeItem('ll_refresh'); sessionStorage.removeItem('ll_workspace');
      }
    } catch { showLogin(); return; }
  }
  showLogin();
})();
