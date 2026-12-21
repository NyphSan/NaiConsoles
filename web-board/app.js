(function () {
  'use strict';

  const cachedCards = (window.BOARD_DATA && Array.isArray(window.BOARD_DATA.cards)) ? window.BOARD_DATA.cards : [];
  const lanes = [
    { id: 'not_started', title: '未开始' }, { id: 'running', title: '进行中' },
    { id: 'blocked', title: '受阻' }, { id: 'review', title: '待验收' },
    { id: 'completed', title: '已完成' }, { id: 'stopped', title: '已停止' },
    { id: 'unknown', title: '状态待核' }
  ];
  const orderKey = 'codexteam-web-board-order-v2';
  const boardElement = document.getElementById('kanban');
  const searchInput = document.getElementById('search');
  const ownerSelect = document.getElementById('owner-filter');
  const statusSelect = document.getElementById('status-filter');
  const projectSelect = document.getElementById('project-filter');
  const historySearch = document.getElementById('history-search');
  const emptyState = document.getElementById('empty-state');
  const cardDialog = document.getElementById('card-dialog');
  const importDialog = document.getElementById('import-dialog');
  const cardLabels = {
    goal: '目标', progress: '当前进度', dependencies: '依赖', blocker: '阻塞 / 限制', next: '下一步',
    role: '负责人角色', thread_id: '线程 ID', source_class: '来源类别', received_at: '接收时间',
    reported_at: '回报时间', report_id: '报告 ID', reviewed_report_id: '被复核报告 ID', coverage_note: '覆盖说明', stale_in_latest_report: '最近报告状态'
  };
  let allCards = [];
  let cardById = new Map();
  let board;
  let loadedFromApi = false;
  let coverageLoaded = false;
  let lastApiData = null;
  let historicalCards = [];
  let order = {};

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, character => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[character]);
  }

  function asText(value) {
    if (value == null || value === '') return '—';
    if (Array.isArray(value)) return value.map(asText).join('、');
    if (typeof value === 'object') return JSON.stringify(value, null, 2);
    return String(value);
  }

  function displayTime(value) {
    if (!value) return '未知';
    const date = new Date(value);
    return isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false}) + ' UTC+8';
  }

  function organizationCard(card) {
    const result = Object.assign({}, card, { _kind: 'organization', _key: 'org:' + String(card.id) });
    result._analysis = window.BOARD_STATE.analyze(result);
    return result;
  }

  function progressCard(task, report, taskIndex) {
    const role = task.role || report.role || '未知岗位';
    const reportId = task.report_id || report.report_id || 'report-' + role;
    const id = task.id || task.task_id || (role + '-' + reportId + '-' + (taskIndex + 1));
    const card = Object.assign({}, task);
    card._kind = 'progress';
    card._key = 'progress:' + String(task.thread_id || report.thread_id || role) + ':' + String(id);
    card.id = id;
    card.title = task.title || task.goal || '未命名岗位任务';
    card.role = role;
    card.thread_id = task.thread_id || report.thread_id || '';
    card.report_id = reportId;
    card.reported_at = task.reported_at || report.reported_at || '';
    card.received_at = task.received_at || report.received_at || '';
    card.coverage_note = task.coverage_note || report.coverage_note || '';
    card.source_class = task.source_class || 'role_self_report';
    card.state = card.state || '未知';
    card.acceptance = card.acceptance && typeof card.acceptance === 'object' ? card.acceptance : { state: '未知', scope: '', acceptor: '', evidence: [] };
    if (!window.BOARD_STATE.retainedReview(card)) delete card.acceptance_review;
    if (card.source_class !== 'board_review') delete card.handoff;
    card._analysis = window.BOARD_STATE.analyze(card);
    return card;
  }

  function normalizeBoard(data) {
    const base = Array.isArray(data.cards) ? data.cards : cachedCards;
    const org = base.map(organizationCard);
    const progress = [];
    (Array.isArray(data.progress_cards) ? data.progress_cards : []).forEach(report => {
      (Array.isArray(report.tasks) ? report.tasks : []).forEach((task, index) => progress.push(progressCard(task, report, index)));
    });
    return org.concat(progress);
  }

  function laneFor(card) {
    return card._analysis.category.id;
  }

  function stateLabel(card) {
    return card._analysis.category.label;
  }

  function initialOrder() {
    const fresh = Object.fromEntries(lanes.map(lane => [lane.id, allCards.filter(card => laneFor(card) === lane.id).map(card => card._key)]));
    try {
      const saved = JSON.parse(localStorage.getItem(orderKey) || 'null');
      if (!saved || typeof saved !== 'object') return fresh;
      return Object.fromEntries(lanes.map(lane => {
        const valid = new Set(fresh[lane.id]);
        const prior = Array.isArray(saved[lane.id]) ? saved[lane.id].map(String).filter(key => valid.has(key)) : [];
        return [lane.id, prior.concat(fresh[lane.id].filter(key => !prior.includes(key)))];
      }));
    } catch (_) { return fresh; }
  }

  function saveOrder() {
    try {
      localStorage.setItem(orderKey, JSON.stringify(order));
      document.getElementById('sort-state').textContent = '本机已保存';
    } catch (_) { document.getElementById('sort-state').textContent = '仅本次'; }
  }

  function stateClass(state) {
    return 'state-' + String(state || '未知').replace(/[\s/]+/g, '-');
  }

  function itemFor(card) {
    const owner = card._analysis.owner;
    const stage = card._kind === 'organization' ? card.stage : (card.progress || card.goal || '岗位自报');
    const next = card._analysis.next;
    const handoff = window.BOARD_STATE.handoffFor(card);
    const group = card._kind === 'organization' ? '组织基础' : '岗位进度';
    const project = card._analysis.project;
    const lastProgress = card._analysis.lastProgressAt;
    return {
      id: card._key,
      title: '<article class="task-card ' + (card._kind === 'progress' ? 'progress-card' : 'organization-card') + '" role="button" tabindex="0" aria-label="打开 ' + escapeHtml(card.id) + '：' + escapeHtml(card.title) + '">' +
        '<div class="task-card-top"><span class="task-id">' + escapeHtml(card.id) + '</span><span class="card-open" aria-hidden="true">↗</span></div>' +
        '<h3>' + escapeHtml(card.title) + '</h3>' +
        '<div class="card-badges"><span class="group-badge">' + group + '</span><span class="project-badge">' + escapeHtml(project.label) + '</span><span class="state-badge ' + stateClass(laneFor(card)) + '">' + escapeHtml(stateLabel(card)) + '</span>' +
          (card._analysis.stopKind ? '<span class="stop-kind-badge">' + escapeHtml(card._analysis.stopKind.label) + '</span>' : '') +
          (card._kind === 'progress' ? '<span class="acceptance-badge">' + (card.source_class === 'board_review' ? '看板复核' : (card.acceptance_review ? '自报进度 · 同范围原接受' : '岗位自报')) + ' · 验收：' + escapeHtml((card.acceptance_review ? card.acceptance_review.state : card.acceptance.state)) + '</span>' : '') + '</div>' +
        '<div class="card-meta"><span class="meta-label">负责人</span><span>' + escapeHtml(owner || '—') + '</span></div>' +
        '<div class="card-meta"><span class="meta-label">实际接受者</span><span>' + escapeHtml((card.acceptance && card.acceptance.acceptor) || '待核') + '</span></div>' +
        '<div class="card-meta"><span class="meta-label">线程 ID</span><span>' + escapeHtml(card.thread_id || '待核') + '</span></div>' +
        '<div class="card-meta"><span class="meta-label">当前状态</span><span>' + escapeHtml(card.state || card.status || '未知') + '</span></div>' +
        '<div class="card-meta"><span class="meta-label">当前进展</span><span>' + escapeHtml(stage || '—') + '</span></div>' +
        '<p class="card-next"><span>' + (handoff ? '后续交接' : '建议动作') + '</span>' + escapeHtml(handoff ? handoff.summary : next) + '</p>' +
        '<div class="card-meta"><span class="meta-label">最后有效动作</span><span>' + escapeHtml(lastProgress === '待补' ? '待补' : displayTime(lastProgress)) + '</span></div>' +
        '<div class="card-meta"><span class="meta-label">阻塞 / 限制</span><span>' + escapeHtml(card.blocker || '无') + '</span></div>' +
        '<p class="status-note">' + ((card.state && /queued|submitted|claimed|未开始|待开始/i.test(String(card.state))) ? 'queued≠running' : '') + ((card.acceptance && /未验收|pending|not_ready/i.test(String(card.acceptance.state))) ? ' · 待验收≠未执行' : '') + '</p>' +
        '<p class="stale-notice" hidden>超过 1 小时无新实际进展</p>' +
        '<p class="classification-reason">' + escapeHtml(card._analysis.category.reason) + '</p></article>'
    };
  }

  function updateOwnerOptions() {
    const selected = ownerSelect.value;
    ownerSelect.replaceChildren(new Option('所有负责人', ''));
    const values = [...new Set(allCards.map(card => card._analysis.owner).filter(Boolean))]
      .sort((a, b) => a.localeCompare(b, 'zh-CN'));
    values.forEach(value => ownerSelect.add(new Option(value, value)));
    if (values.includes(selected)) ownerSelect.value = selected;
    const selectedProject = projectSelect.value;
    projectSelect.replaceChildren(new Option('所有项目', ''));
    const projects = [...new Map(allCards.map(card => [card._analysis.project.id, card._analysis.project])).values()]
      .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'));
    projects.forEach(project => projectSelect.add(new Option(project.label, project.id)));
    if (projects.some(project => project.id === selectedProject)) projectSelect.value = selectedProject;
  }

  function renderBoard() {
    cardById = new Map(allCards.concat(historicalCards).map(card => [card._key, card]));
    order = initialOrder();
    const boardData = lanes.map(lane => {
      const keys = order[lane.id] || [];
      const items = keys.map(key => cardById.get(key)).filter(Boolean).map(itemFor);
      const collapseControl = lane.id === 'completed' || lane.id === 'stopped' ? '<button class="lane-toggle" type="button" aria-expanded="false">展开 · 显示 ' + items.length + '</button>' : '';
      return { id: lane.id, dragTo: [lane.id], title: '<span class="lane-heading">' + escapeHtml(lane.title) + collapseControl + '<span class="lane-count">' + items.length + '</span></span>', item: items };
    });
    boardElement.replaceChildren();
    board = new jKanban({
      element: '#kanban', boards: boardData, dragBoards: false, dragItems: true,
      gutter: '14px', widthBoard: '276px', responsive: 0,
      dropEl: function (_el, target, sourceElement) {
        const source = sourceElement && sourceElement.closest('.kanban-board');
        const destination = target && target.closest('.kanban-board');
        return Boolean(source && destination && source.dataset.id === destination.dataset.id);
      },
      dragendEl: function () { saveVisibleOrder(); applyFilters(); }
    });
    updateOwnerOptions();
    renderHistoryResults();
    boardElement.querySelectorAll('.kanban-board[data-id="completed"], .kanban-board[data-id="stopped"]').forEach(column => column.classList.add('is-collapsed'));
    applyFilters();
    updateSortLabel();
  }

  function updateSortLabel() {
    const saved = order && lanes.some(lane => {
      const current = (order[lane.id] || []).join('|');
      const actual = allCards.filter(card => laneFor(card) === lane.id).map(card => card._key).join('|');
      return current !== actual;
    });
    document.getElementById('sort-state').textContent = saved ? '本机已保存' : '默认顺序';
  }

  function saveVisibleOrder() {
    lanes.forEach(lane => {
      const column = boardElement.querySelector('.kanban-board[data-id="' + lane.id + '"]');
      if (column) order[lane.id] = [...column.querySelectorAll('.kanban-item')].map(item => item.dataset.eid).filter(key => cardById.has(key));
    });
    saveOrder();
  }

  function searchText(card) {
    return JSON.stringify(card).toLocaleLowerCase();
  }

  function applyFilters() {
    const query = searchInput.value.trim().toLocaleLowerCase();
    const owner = ownerSelect.value;
    const project = projectSelect.value;
    const stateFilter = statusSelect.value;
    let visible = 0;
    const counts = Object.fromEntries(lanes.map(lane => [lane.id, 0]));
    boardElement.querySelectorAll('.kanban-item').forEach(item => {
      const card = cardById.get(item.dataset.eid || '');
      const matchesBase = Boolean(card && (!owner || card._analysis.owner === owner) && (!project || card._analysis.project.id === project) && (!query || searchText(card).includes(query)));
      const show = Boolean(matchesBase && (stateFilter === 'all' || laneFor(card) === stateFilter));
      item.hidden = !show;
      if (show) { visible += 1; counts[laneFor(card)] += 1; }
      const staleNotice = item.querySelector('.stale-notice');
      if (staleNotice) staleNotice.hidden = !window.BOARD_STATE.isStale(card);
    });
    boardElement.querySelectorAll('.kanban-board').forEach(column => {
      const count = column.querySelector('.lane-count');
      if (count) count.textContent = String(counts[column.dataset.id] || 0);
      const toggle = column.querySelector('.lane-toggle');
      if (toggle) toggle.textContent = window.BOARD_STATE.laneToggleLabel(column.classList.contains('is-collapsed'), counts[column.dataset.id] || 0);
    });
    updateStats(counts, owner, project, query);
    const statusLabel = statusFilterLabel(stateFilter);
    document.getElementById('filter-summary').textContent = '当前筛选：' + (project ? projectSelect.selectedOptions[0].textContent : '全部项目') + ' · ' + (owner || '所有负责人') + ' · ' + statusLabel + ' · ' + (query ? '搜索“' + searchInput.value.trim() + '”' : '无搜索词');
    emptyState.hidden = visible > 0;
    emptyState.textContent = allCards.length ? '没有符合当前项目、主责、搜索和状态条件的任务。' : '当前API与快照均没有任务数据。';
  }

  function updateStats(counts, owner, project, query) {
    document.getElementById('stat-total').textContent = String(Object.values(counts).reduce((sum, count) => sum + count, 0));
    const labels = Object.assign({}, window.BOARD_STATE.LABELS);
    const host = document.getElementById('category-counts');
    host.querySelectorAll('.category-stat').forEach(node => node.remove());
    lanes.forEach(lane => {
      const card = document.createElement('div');
      card.className = 'summary-card category-stat';
      card.innerHTML = '<span class="summary-label">' + escapeHtml(labels[lane.id]) + '</span><strong>' + String(counts[lane.id] || 0) + '</strong><span class="summary-caption">当前筛选范围</span>';
      host.appendChild(card);
    });
  }

  function statusFilterLabel(value) {
    if (value === 'all') return '全部状态';
    return (window.BOARD_STATE.LABELS[value] || '状态待核');
  }

  function renderInventory(data) {
    const summary = window.BOARD_STATE.summarizeInventory(data, allCards);
    document.getElementById('inventory-bound').textContent = String(summary.boundTaskCount);
    document.getElementById('inventory-historical').textContent = String(summary.historicalUniqueTaskCount);
    document.getElementById('inventory-legacy-records').textContent = String(summary.historicalRecordCount);
    document.getElementById('inventory-duplicate-records').textContent = String(summary.duplicateBoundRecordCount);
    document.getElementById('inventory-total-known').textContent = String(summary.totalKnownTaskCount);
    document.getElementById('inventory-org').textContent = String(summary.organizationCardCount);
  }

  function renderHistoryResults() {
    const query = historySearch ? historySearch.value.trim().toLocaleLowerCase() : '';
    const visible = historicalCards.filter(card => !query || searchText(card).includes(query));
    const historicalUnique = lastApiData && window.BOARD_STATE.summarizeInventory(lastApiData, allCards).historicalUniqueTaskCount || 0;
    document.getElementById('history-count').textContent = '（' + historicalCards.length + ' 条记录，' + historicalUnique + ' 个历史独有任务；当前显示 ' + visible.length + '）';
    document.getElementById('history-results').innerHTML = visible.length ? visible.map(card =>
      '<button type="button" class="history-row" data-history-key="' + escapeHtml(card._key) + '"><strong>' + escapeHtml(card.id) + ' · ' + escapeHtml(card.title) + '</strong><span>' + escapeHtml(card.role) + ' · 旧身份只读</span></button>'
    ).join('') : '<p class="muted-line">' + (historicalCards.length ? '没有匹配的历史记录。' : '没有历史绑定记录。') + '</p>';
  }

  function evidenceHref(path) {
    const value = String(path || '').replace(/\\/g, '/');
    const root = 'E:/dev/CodexTeam/outputs/2026-10-28-organization-foundation-assistant/';
    if (!value.startsWith(root)) return '';
    const relative = value.slice(root.length);
    if (!relative || relative.split('/').some(part => !part || part === '.' || part === '..')) return '';
    return '/evidence?path=' + encodeURIComponent(value);
  }

  function evidenceItems(value) {
    if (typeof value === 'string' && value) return [{ label: '证据', path: value }];
    if (!Array.isArray(value)) return [];
    return value.map((entry, index) => typeof entry === 'string' ? { label: '证据 ' + (index + 1), path: entry } : (entry || {}));
  }

  function renderEvidence(value, label) {
    const list = evidenceItems(value);
    if (!list.length) return '<section class="detail-field evidence-field"><h3>' + escapeHtml(label) + '</h3><p>暂无证据</p></section>';
    const rows = list.map((entry, index) => {
      const name = entry.label || ('证据 ' + (index + 1));
      const path = entry.path || entry.url || '';
      const href = evidenceHref(path);
      const sourceTime = entry.source_time || entry.received_at || '';
      return '<li><div><strong>' + escapeHtml(name) + '</strong>' +
        (href ? '<a href="' + escapeHtml(href) + '" target="_blank" rel="noopener">打开本机证据 ↗</a>' : '<span class="path-text">' + escapeHtml(path || '路径未提供') + '</span>') +
        (sourceTime ? '<small>证据源时间：' + escapeHtml(sourceTime) + '</small>' : '') + '</div></li>';
    }).join('');
    return '<section class="detail-field evidence-field"><h3>' + escapeHtml(label) + '</h3><ul class="evidence-list">' + rows + '</ul></section>';
  }

  function detailField(label, value) {
    return '<section class="detail-field"><h3>' + escapeHtml(label) + '</h3><p>' + escapeHtml(asText(value)) + '</p></section>';
  }

  function renderHandoff(card) {
    const resolved = window.BOARD_STATE.resolveHandoff(card, allCards);
    if (!resolved) return '';
    const links = resolved.links.map(link => {
      if (!link.matches.length) return '<li><strong>' + escapeHtml(link.id) + '</strong> · 待核：当前已加载任务中未找到此 ID。</li>';
      return link.matches.map(match => '<li><strong>' + escapeHtml(match.id) + '</strong> · ' + escapeHtml(match.role || match.owner || '负责人待核') + ' · 当前分类：' + escapeHtml(match.category.label) + ' · 当前下一步：' + escapeHtml(match.next) + '</li>').join('');
    }).join('');
    return '<section class="detail-field handoff-field"><h3>后续交接</h3><p>' + escapeHtml(resolved.handoff.summary) + '</p><ul>' + (links || '<li>没有明确关联任务 ID。</li>') + '</ul></section>';
  }

  function openCard(key) {
    const card = cardById.get(String(key));
    if (!card) return;
    document.getElementById('dialog-id').textContent = String(card.id || '');
    document.getElementById('dialog-title').textContent = String(card.title || '');
    let body = '<div class="detail-badges"><span class="group-badge">' + (card._kind === 'organization' ? '组织基础' : '岗位进度') + '</span><span class="state-badge">' + escapeHtml(stateLabel(card)) + '</span><span class="project-badge">' + escapeHtml(card._analysis.project.label) + '</span></div>' +
      detailField('派生分类依据', card._analysis.category.reason) + detailField('实际主责（原字段）', card._analysis.owner) +
      detailField('最后实际进展时间（只取明确动作时间字段）', card._analysis.lastProgressAt === '待补' ? '待补' : displayTime(card._analysis.lastProgressAt));
    if (card._analysis.stopKind) {
      body += '<div class="detail-badges"><span class="stop-kind-badge">' + escapeHtml(card._analysis.stopKind.label) + '</span></div>' +
        detailField('停止类型（派生）', card._analysis.stopKind.label) + detailField('停止类型依据', card._analysis.stopKind.reason);
    }
    if (card._kind === 'organization') {
      body += detailField('原组织卡状态', card.status) + detailField('负责人', card.owner) + detailField('阶段', card.stage) +
        detailField('依赖', card.dependency) + detailField('当前结果', card.result) + detailField('阻塞 / 限制', card.blocker) +
        detailField('下一步', card.next) + detailField('原记录验收描述（非当前验收状态）', card.acceptance) + renderEvidence(card.evidence, '原组织记录证据');
    } else {
      const isBoardReview = card.source_class === 'board_review';
      const hasRetainedReview = Boolean(card.acceptance_review);
      body += (card._kind === 'history' ? '<p class="history-readonly-note">这是旧绑定历史记录，仅供检索，不代表当前授权或任务状态已恢复。</p>' : '') +
        '<p class="status-note">状态与验收是两个字段。待验收只表示独立验收尚未完成，不等于未执行。queued 也不等于 running。</p>' +
        '<span class="acceptance-badge">' + (isBoardReview ? '看板复核' : (hasRetainedReview ? '岗位当前进度自报 · 同范围原接受已核' : '岗位当前进度自报')) + ' · 验收：' + escapeHtml((hasRetainedReview ? card.acceptance_review.state : card.acceptance.state) || '未知') + '</span>' +
        detailField('任务 ID', card.id) + detailField('目标', card.goal) + detailField('进度', card.progress) +
        detailField(isBoardReview ? '看板复核状态' : '岗位状态（自报）', card.state) + detailField(isBoardReview ? '看板复核验收状态' : (hasRetainedReview ? '当前自报验收状态' : '验收状态（岗位自报，未独立核验）'), card.acceptance.state) + detailField('验收范围（当前记录）', card.acceptance.scope) +
        detailField('实际接受者（当前记录）', card.acceptance.acceptor ? (String(card.acceptance.acceptor).startsWith('thread:') ? '指定验收线程（内部已绑定）' : card.acceptance.acceptor) : '尚无记录') + (hasRetainedReview ? detailField('同范围原接受核验', '来自服务器校验的不可变复核报告 ' + card.acceptance_review.report_id + '；范围与当前 state/scope/acceptor/evidence 完全相同。') + detailField('原接受人', String(card.acceptance_review.acceptor || '').startsWith('thread:') ? '指定验收线程（内部已绑定）' : card.acceptance_review.acceptor) + detailField('原接受范围', card.acceptance_review.scope) + renderEvidence(card.acceptance_review.evidence, '原接受证据') : '') +
        detailField('依赖', card.dependencies) + detailField('阻塞 / 限制', card.blocker) +
        '<p class="board-explanation">待验收表示执行结果已提交，尚未完成独立验收。它不会阻止其他可执行任务继续推进。</p>' +
        renderHandoff(card) + detailField('建议动作（原记录）', card.next) + detailField('负责人角色', card.role) + (card.thread_id ? detailField('工作归属', '当前主控台工作线程（内部标识已收纳到原始记录）') : '') +
        detailField('来源类别', card.source_class) + detailField(isBoardReview ? '复核时间' : '自报时间', displayTime(card.reported_at)) + detailField('本机接收时间', displayTime(card.received_at)) +
        (isBoardReview ? detailField('被复核报告 ID', card.reviewed_report_id) : '') +
        detailField('报告 ID', card.report_id) + detailField('最近报告状态', card.stale_in_latest_report ? '此任务未出现在该岗位最近一次报告中' : '当前报告中的任务') +
        (card.execution_authorization ? detailField('执行授权轴', card.execution_authorization) : '') +
        (card.stop_type || card.stop_reason || card.explicit_stop ? detailField('暂停/取消轴', card.stop_type || card.stop_reason || card.explicit_stop) : '') +
        (card.coverage_note ? detailField('覆盖说明', card.coverage_note) : '') + renderEvidence(card.acceptance.evidence, '验收证据') + renderEvidence(card.evidence, '进度来源证据');
    }
    const original = Object.assign({}, card);
    delete original._analysis; delete original._kind; delete original._key;
    body += '<details class="raw-record"><summary>展开原始字段与值</summary><pre>' + escapeHtml(JSON.stringify(original, null, 2)) + '</pre></details>';
    document.getElementById('dialog-body').innerHTML = body;
    if (typeof cardDialog.showModal === 'function') cardDialog.showModal();
    else cardDialog.setAttribute('open', '');
    document.getElementById('dialog-close').focus();
  }

  function setLoadStatus(ok, message) {
    const dot = document.getElementById('load-dot');
    dot.classList.toggle('status-dot-warning', !ok);
    document.getElementById('load-status').textContent = message;
    const received = ok && lastApiData && Array.isArray(lastApiData.role_coverage) ? lastApiData.role_coverage.map(row => row.received_at).filter(Boolean).sort().pop() : null;
    document.getElementById('updated-date').textContent = received ? displayTime(received) : (window.BOARD_DATA.updated || '—');
  }

  function renderCoverage(data) {
    const coverage = Array.isArray(data.role_coverage) ? data.role_coverage : [];
    coverageLoaded = true;
    const reported = coverage.filter(role => role.state === 'reported');
    const pending = coverage.filter(role => role.state !== 'reported');
    document.getElementById('coverage-expected').textContent = String(coverage.length);
    document.getElementById('coverage-reported').textContent = String(reported.length);
    document.getElementById('coverage-pending').textContent = String(pending.length);
    document.getElementById('coverage-summary').textContent = coverage.length ? '岗位覆盖来自本机服务的当前接收记录；未回报岗位不代表无任务。' : '服务未提供岗位覆盖数据。';
    document.getElementById('coverage-roles').innerHTML = coverage.map(role => {
      const isReported = role.state === 'reported';
      return '<div class="coverage-role ' + (isReported ? 'reported' : 'not-reported') + '"><strong>' + escapeHtml(role.role || '未知岗位') + '</strong><span>' + (isReported ? '已回报' : '待回') + '</span>' +
        '<small>' + escapeHtml(isReported ? ((role.source_class === 'role_self_report' ? '岗位自报 · ' : '') + displayTime(role.received_at)) : '尚无岗位回报记录') + '</small>' +
        (role.coverage_note ? '<small>' + escapeHtml(role.coverage_note) + '</small>' : '') + '</div>';
    }).join('');
  }

  async function refreshBoard() {
    const button = document.getElementById('refresh-board');
    button.disabled = true;
    button.textContent = '正在刷新…';
    try {
      const response = await fetch('/api/board', { method: 'GET', cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!response.ok) throw new Error('GET /api/board 返回 HTTP ' + response.status + ' ' + response.statusText);
      const data = await response.json();
      if (!data || !Array.isArray(data.cards)) throw new Error('接口响应缺少 cards 数组');
      lastApiData = data;
      allCards = normalizeBoard(data);
      historicalCards = (Array.isArray(data.historical_records) ? data.historical_records : []).map((record, index) => {
        const card = progressCard(record, record, index);
        card._kind = 'history'; card._key = 'history:' + String(record.thread_id || '') + ':' + String(record.role || '') + ':' + String(record.id || index);
        card._analysis = window.BOARD_STATE.analyze(card);
        return card;
      });
      loadedFromApi = true;
      renderCoverage(data);
      renderInventory(data);
      renderBoard();
      setLoadStatus(true, '岗位进度已加载');
    } catch (error) {
      allCards = cachedCards.map(organizationCard);
      historicalCards = [];
      loadedFromApi = false;
      cardById = new Map(allCards.map(card => [card._key, card]));
      document.getElementById('coverage-expected').textContent = '—';
      document.getElementById('coverage-reported').textContent = '—';
      document.getElementById('coverage-pending').textContent = '—';
      document.getElementById('coverage-summary').textContent = '岗位进度未加载：' + (error && error.message ? error.message : '本机接口不可用');
      document.getElementById('coverage-roles').replaceChildren();
      ['inventory-bound','inventory-historical','inventory-legacy-records','inventory-duplicate-records','inventory-total-known','inventory-org'].forEach(id => { document.getElementById(id).textContent = '—'; });
      renderHistoryResults();
      renderBoard();
      setLoadStatus(false, '岗位进度未加载');
    } finally {
      button.disabled = false;
      button.textContent = '刷新进度';
    }
  }

  const fileInput = document.getElementById('progress-file');
  const submitButton = document.getElementById('submit-progress');
  const importError = document.getElementById('import-error');
  let selectedPayload = null;

  fileInput.addEventListener('change', async () => {
    selectedPayload = null;
    submitButton.disabled = true;
    importError.classList.remove('success');
    importError.hidden = true;
    const file = fileInput.files && fileInput.files[0];
    document.getElementById('file-name').textContent = file ? file.name + ' · ' + file.size + ' bytes' : '尚未选择文件';
    if (!file) return;
    try {
      selectedPayload = JSON.parse(await file.text());
      if (!selectedPayload || typeof selectedPayload !== 'object' || Array.isArray(selectedPayload)) throw new Error('顶层内容必须是 JSON 对象');
      submitButton.disabled = false;
    } catch (error) {
      importError.textContent = '文件解析失败：' + error.message;
      importError.hidden = false;
    }
  });

  submitButton.addEventListener('click', async () => {
    if (!selectedPayload) return;
    submitButton.disabled = true;
    submitButton.textContent = '正在提交…';
    importError.hidden = true;
    try {
      const response = await fetch('/api/progress', {
        method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(selectedPayload)
      });
      const text = await response.text();
      let body;
      try { body = text ? JSON.parse(text) : {}; } catch (_) { body = { message: text }; }
      if (!response.ok) {
        const detail = body.error || body.message || body.detail || JSON.stringify(body);
        throw new Error('HTTP ' + response.status + ': ' + detail);
      }
      importError.textContent = '提交成功：岗位 ' + (body.role || selectedPayload.role || '未知') +
        '，任务 ' + (body.task_count == null ? '—' : body.task_count) + ' 项，接收时间 ' + (body.received_at || '未知') +
        (body.idempotent ? '（重复内容已安全去重）' : '');
      importError.classList.add('success');
      importError.hidden = false;
      await refreshBoard();
    } catch (error) {
      importError.classList.remove('success');
      importError.textContent = '提交失败：' + error.message;
      importError.hidden = false;
    } finally {
      submitButton.disabled = !selectedPayload;
      submitButton.textContent = '提交到本机看板';
    }
  });

  boardElement.addEventListener('click', event => {
    const historyRow = event.target.closest('.history-row');
    if (historyRow) { openCard(historyRow.dataset.historyKey); return; }
    const toggle = event.target.closest('.lane-toggle');
    if (toggle) {
      event.preventDefault(); event.stopPropagation();
      const column = toggle.closest('.kanban-board');
      const collapsed = column.classList.toggle('is-collapsed');
      const count = column.querySelector('.lane-count');
      toggle.textContent = window.BOARD_STATE.laneToggleLabel(collapsed, count ? count.textContent : 0);
      toggle.setAttribute('aria-expanded', String(!collapsed));
      return;
    }
    if (event.target.closest('a')) return;
    const item = event.target.closest('.kanban-item');
    if (item) openCard(item.dataset.eid);
  });
  boardElement.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const target = event.target.closest('.task-card');
    if (!target) return;
    event.preventDefault();
    const item = target.closest('.kanban-item');
    if (item) openCard(item.dataset.eid);
  });
  searchInput.addEventListener('input', applyFilters);
  if (historySearch) historySearch.addEventListener('input', renderHistoryResults);
  document.getElementById('history-results').addEventListener('click', event => {
    const row = event.target.closest('.history-row');
    if (row) openCard(row.dataset.historyKey);
  });
  ownerSelect.addEventListener('change', applyFilters);
  projectSelect.addEventListener('change', applyFilters);
  window.setInterval(() => boardElement.querySelectorAll('.kanban-item').forEach(item => {
    const card = cardById.get(item.dataset.eid || '');
    const notice = item.querySelector('.stale-notice');
    if (card && notice) notice.hidden = !window.BOARD_STATE.isStale(card);
  }), 60000);
  statusSelect.addEventListener('change', applyFilters);
  document.getElementById('clear-filters').addEventListener('click', () => {
    searchInput.value = ''; ownerSelect.value = ''; projectSelect.value = ''; statusSelect.value = 'all'; applyFilters();
  });
  document.getElementById('sync-inbox').addEventListener('click', async () => {
    const button = document.getElementById('sync-inbox');
    const feedback = document.getElementById('inbox-sync-feedback');
    button.disabled = true; button.textContent = '正在同步…'; feedback.hidden = true;
    try {
      const response = await fetch('/api/import-inbox', {method:'POST', headers:{Accept:'application/json'}});
      const body = await response.json();
      if (!response.ok || !Array.isArray(body.results)) throw new Error(body.error || ('HTTP ' + response.status));
      const counts = {imported:0,idempotent:0,missing:0,error:0};
      body.results.forEach(row => { if (Object.hasOwn(counts,row.state)) counts[row.state]++; });
      const errors = body.results.filter(row => row.state === 'error').map(row => row.role + '：' + row.error);
      feedback.textContent = '收件箱同步：新入板 ' + counts.imported + '，幂等去重 ' + counts.idempotent + '，未提供 ' + counts.missing + '，错误 ' + counts.error + (errors.length ? '。' + errors.join('；') : '。旧任务与历史保留。');
      await refreshBoard();
    } catch (error) { feedback.textContent = '收件箱同步失败：' + error.message + '；原文件保留，未自动重试。'; }
    finally {feedback.hidden = false; button.disabled = false; button.textContent = '同步收件箱';}
  });
  document.getElementById('refresh-board').addEventListener('click', refreshBoard);
  document.getElementById('reset-order').addEventListener('click', () => {
    localStorage.removeItem(orderKey);
    renderBoard();
  });
  document.getElementById('dialog-close').addEventListener('click', () => cardDialog.close());
  cardDialog.addEventListener('click', event => { if (event.target === cardDialog) cardDialog.close(); });
  document.getElementById('open-import').addEventListener('click', () => {
    importError.hidden = true;
    importError.classList.remove('success');
    if (typeof importDialog.showModal === 'function') importDialog.showModal(); else importDialog.setAttribute('open', '');
  });
  document.getElementById('import-close').addEventListener('click', () => importDialog.close());
  importDialog.addEventListener('click', event => { if (event.target === importDialog) importDialog.close(); });

  allCards = cachedCards.map(organizationCard);
  renderBoard();
  setLoadStatus(false, '岗位进度未加载');
  refreshBoard();
}());
