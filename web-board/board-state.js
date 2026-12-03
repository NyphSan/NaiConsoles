(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.BOARD_STATE = api;
}(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  const LABELS = {
    not_started: '未开始', running: '进行中', blocked: '受阻', review: '待验收',
    completed: '已完成', stopped: '已停止', unknown: '状态待核'
  };
  const STOP_RE = /已暂停|暂停中|已取消|已终止|已停止|取消结束/;
  const WAIT_RE = /等待条件|受阻|等待中|待决定|阻塞中/;
  const DELIVERY_RE = /已交付|已完成|有限交付|部分交付|已提交验收|交付结果/;
  const PLAN_RE = /^(计划|准备|待开始|尚未开始|仅领取|已领取|已提交|queued|submitted|claimed|start(ed)?)(\b|[:：，,。；;\s])/i;
  const NO_ACTION_RE = /无新的有效进展|正在等待领取完成|等待领取|等待执行|待领取|尚未执行|尚未开始|仅领取|已领取|仅提交|已提交|计划中|准备中|下一步计划|后续计划|will (?:start|do|implement|check)|waiting (?:for|to)|queued|submitted|claimed/i;
  const ACTION_RE = /已(?:读取|核对|复核|完成|建立|创建|新增|修改|运行|实测|检查|验证|提交|写入|修复|实现|测试|记录|导入|同步|比较|确认|收集|生成|接入|产出|交付|更新|实走|对照)|(?:读取|核对|复核|完成|建立|创建|新增|修改|运行|实测|检查|验证|提交|写入|修复|实现|测试|记录|导入|同步|比较|确认|收集|生成|接入|产出|交付|更新|实走|对照)(?:了|过)|executed|implemented|created|modified|verified|tested|confirmed|delivered|completed/i;
  const NEUTRAL_BLOCKER_RE = /^(?:无(?:新|待办|遗留|新增|已知|明显|当前)?(?:阻塞|障碍|问题|依赖|尾项|风险|限制|等待条件)?|没有(?:待办|阻塞|障碍|问题|依赖|尾项|风险|限制)?|暂无(?:待办|阻塞|障碍|问题|依赖|尾项|风险|限制)?|不适用|none|n\/a)[。.!！]?$/i;

  function text(value) {
    if (value == null) return '';
    if (Array.isArray(value)) return value.map(text).filter(Boolean).join('；');
    if (typeof value === 'object') return Object.keys(value).length ? JSON.stringify(value) : '';
    return String(value).trim();
  }
  function first(card, keys) {
    for (const key of keys) if (card && card[key] != null && text(card[key])) return card[key];
    return '';
  }
  function hasContent(value) { return Boolean(text(value)); }
  function isNeutral(value) { return !hasContent(value) || NEUTRAL_BLOCKER_RE.test(text(value)); }
  function progressIsAction(card) {
    const explicit = first(card, ['actual_action', 'last_action', 'action_evidence']);
    if (hasContent(explicit) && !NO_ACTION_RE.test(text(explicit)) && ACTION_RE.test(text(explicit))) return true;
    const value = first(card, ['progress', 'result', 'current_step']);
    const raw = text(value);
    if (!raw || PLAN_RE.test(raw) || NO_ACTION_RE.test(raw)) return false;
    return ACTION_RE.test(raw);
  }
  function lastProgress(card) {
    const stamp = first(card, ['last_progress_at', 'last_valid_action_at', 'progress_at']);
    return stamp && Number.isFinite(new Date(stamp).getTime()) ? stamp : '';
  }
  function hasValidProgressTime(card) {
    const stamp = lastProgress(card);
    return Boolean(stamp && Number.isFinite(new Date(stamp).getTime()));
  }
  function isStale(card, now) {
    if (classify(card).id !== 'running') return false;
    const stamp = lastProgress(card);
    if (!stamp || !Number.isFinite(new Date(stamp).getTime())) return false;
    const then = new Date(stamp).getTime();
    const current = now == null ? Date.now() : new Date(now).getTime();
    return Number.isFinite(then) && Number.isFinite(current) && current >= then && current - then > 60 * 60 * 1000;
  }
  function explicitStopped(card) {
    const state = text(first(card, ['state', 'status']));
    const disposition = text(first(card, ['stop_type', 'stop_reason', 'authorization_state', 'stop_state']));
    const authorization = card && card.execution_authorization && typeof card.execution_authorization === 'object' ? card.execution_authorization : {};
    const decision = text(first(authorization, ['decision', 'action', 'state']));
    const refused = authorization.authorized === false || authorization.can_continue === false;
    return state === '已暂停' || STOP_RE.test(state) || STOP_RE.test(disposition) ||
      card && (card.explicitly_stopped === true || card.explicit_stop === true) ||
      (refused && /pause|cancel|stop|暂停|取消|终止|停止/i.test(decision));
  }
  function stopKind(card) {
    const source = card || {};
    const authorization = source.execution_authorization && typeof source.execution_authorization === 'object' ? source.execution_authorization : {};
    const state = text(first(source, ['state', 'status']));
    const typedFields = [first(source, ['stop_type']), first(source, ['stop_state']), first(source, ['authorization_state']), first(authorization, ['decision', 'action', 'state'])].map(text).filter(Boolean);
    const reason = text(first(source, ['stop_reason']));
    const pause = state === '已暂停' || state === '暂停中' || typedFields.some(value => /^(pause|paused|暂停|暂停中)$/i.test(value)) ||
      /^(?:已|明确|用户明确)?暂停(?:任务|项目|生产)?(?:中|执行)?[。.!！]?$/i.test(reason);
    const ended = /^(已取消|取消结束|已终止|已结束)$/.test(state) || typedFields.some(value => /^(cancel|cancelled|canceled|terminate|terminated|取消|终止|取消结束)$/i.test(value)) ||
      /^(?:已|明确|用户明确)(?:取消|终止)(?:任务|项目|执行)?(?:并结束|结束)?[。.!！]?$/i.test(reason);
    if (pause && !ended) return { id: 'pause', label: '暂停·需明确恢复授权', reason: '原状态或明确授权字段标记暂停；恢复前需取得明确授权。' };
    if (ended && !pause) return { id: 'ended', label: '取消/终止·已结束', reason: '原状态或明确授权字段标记取消/终止。' };
    return { id: 'unknown', label: '停止类型待核', reason: pause && ended ? '暂停与取消/终止字段相互冲突。' : '原记录只说明已停止，未提供明确暂停或结束类型。' };
  }
  function retainedReview(card) {
    const source = card || {};
    const review = source.acceptance_review;
    if (!review || typeof review !== 'object') return null;
    const current = source.acceptance && typeof source.acceptance === 'object' ? source.acceptance : {};
    function canonical(value) {
      if (Array.isArray(value)) return value.map(canonical);
      if (value && typeof value === 'object') return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
      return value;
    }
    const defaults = { state: '未知', scope: '', acceptor: '未知', evidence: [] };
    const signature = value => JSON.stringify(canonical(Object.fromEntries(Object.keys(defaults).map(key => [key, Object.prototype.hasOwnProperty.call(value, key) ? value[key] : defaults[key]]))));
    return signature(current) === signature(review) ? review : null;
  }
  function handoffFor(card) {
    const source = card || {};
    if (source._kind === 'history' || explicitStopped(source)) return null;
    let candidate = null;
    if (text(source.source_class) === 'board_review') candidate = source.handoff;
    else {
      const review = retainedReview(source);
      candidate = review && review.handoff;
    }
    if (!candidate || typeof candidate !== 'object' || typeof candidate.summary !== 'string' || !candidate.summary.trim() || !Array.isArray(candidate.task_ids)) return null;
    if (!candidate.task_ids.every(id => typeof id === 'string' && id.trim())) return null;
    return { summary: candidate.summary.trim(), task_ids: candidate.task_ids.map(id => id.trim()) };
  }
  function resolveHandoff(card, cards) {
    const handoff = handoffFor(card);
    if (!handoff) return null;
    const current = Array.isArray(cards) ? cards : [];
    return { handoff: handoff, links: handoff.task_ids.map(id => {
      const matches = current.filter(item => item && item._kind === 'progress' && String(item.id) === id);
      return { id: id, matches: matches.map(item => ({ id: item.id, role: item.role, owner: analyze(item).owner,
        category: classify(item), next: classify(item).id === 'completed' && handoffFor(item) ? handoffFor(item).summary : analyze(item).next })) };
    }) };
  }
  function laneToggleLabel(collapsed, count) {
    const visibleCount = Number.isFinite(Number(count)) ? Number(count) : 0;
    return (collapsed ? '展开 · 显示 ' : '折叠 · 隐藏 ') + visibleCount;
  }

  function classify(card) {
    const source = card || {};
    const state = text(first(source, ['state', 'status']));
    const acceptanceReview = retainedReview(source);
    const acceptance = acceptanceReview || (source.acceptance && typeof source.acceptance === 'object' ? source.acceptance : {});
    const acceptanceState = text(acceptance.state);
    const acceptor = text(acceptance.acceptor);
    const acceptanceEvidence = acceptance.evidence;
    const hasAcceptanceEvidence = Array.isArray(acceptanceEvidence) ? acceptanceEvidence.some(hasContent) : hasContent(acceptanceEvidence);
    const explicitAccepted = acceptanceState === '已验收' || acceptanceState === '验收通过';
    const isReviewSource = text(source.source_class) === 'board_review' || Boolean(acceptanceReview);
    const blocker = first(source, ['blocker', 'blocking_reason', 'waiting_for']);
    const dependencies = first(source, ['wait_for', 'waiting_on', 'dependencies', 'dependency']);

    if (explicitStopped(source)) return { id: 'stopped', label: LABELS.stopped, reason: '存在明确暂停、取消或终止记录；保留原状态及进度。' };

    if (state === '已完成' || DELIVERY_RE.test(state)) {
      if (explicitAccepted && isReviewSource && acceptor && hasAcceptanceEvidence) {
        return { id: 'completed', label: LABELS.completed, reason: '看板复核来源包含指定验收者与验收证据。' };
      }
      if (explicitAccepted && (!isReviewSource || !acceptor || !hasAcceptanceEvidence)) {
        return { id: 'unknown', label: LABELS.unknown, reason: '记录自报已验收或验收依据不完整，缺少指定复核身份/证据。' };
      }
      if (hasContent(first(source, ['progress', 'result', 'evidence']))) {
        return { id: 'review', label: LABELS.review, reason: '已有交付记录，当前验收未满足独立完成条件。' };
      }
      return { id: 'unknown', label: LABELS.unknown, reason: '标记交付但没有可识别的交付结果。' };
    }

    if (WAIT_RE.test(state) || (/有问题/.test(state) && !isNeutral(blocker) && hasContent(blocker))) {
      const hasReason = (!isNeutral(blocker) && hasContent(blocker)) || (!isNeutral(dependencies) && hasContent(dependencies));
      if (!hasReason) return { id: 'unknown', label: LABELS.unknown, reason: '状态标记等待/问题，但没有具体障碍、等待对象或恢复条件。' };
      const details = [hasContent(blocker) && !isNeutral(blocker) ? '阻塞：' + text(blocker) : '', hasContent(dependencies) && !isNeutral(dependencies) ? '等待条件：' + text(dependencies) : ''].filter(Boolean).join('；');
      return { id: 'blocked', label: LABELS.blocked, reason: details };
    }

    if (/待开始|未开始|queued|submitted|claimed|仅领取/i.test(state)) {
      if (progressIsAction(source) || hasValidProgressTime(source)) return { id: 'unknown', label: LABELS.unknown, reason: '状态仍标记未开始，但同时存在实际进展记录，需核对矛盾。' };
      return { id: 'not_started', label: LABELS.not_started, reason: '当前记录没有可确认的实际执行动作。' };
    }

    if (/进行中|running|active/i.test(state)) {
      if (progressIsAction(source) || hasValidProgressTime(source)) return { id: 'running', label: LABELS.running, reason: '有实质进度或有效动作时间记录。' };
      return { id: 'unknown', label: LABELS.unknown, reason: '仅有进行中状态，未找到可靠实际动作/进展。' };
    }

    if (/已验收|通过|完成/.test(acceptanceState)) {
      return { id: 'unknown', label: LABELS.unknown, reason: '验收字段与任务状态不一致，且缺少可确认的看板复核结论。' };
    }
    return { id: 'unknown', label: LABELS.unknown, reason: '现有字段不足以判定状态。' };
  }

  function inferProject(card) {
    const explicit = text(card && card.project);
    return explicit ? { id: explicit, label: explicit, inferred: false } : { id: 'unknown', label: '项目待核', inferred: true };
  }

  function analyze(card) {
    const category = classify(card);
    const project = inferProject(card || {});
    return {
      category: category,
      stopKind: category.id === 'stopped' ? stopKind(card) : null,
      project: project,
      owner: text(first(card || {}, ['owner', 'actual_owner', 'role'])) || '待核',
      next: text(first(card || {}, ['next', 'current_step'])) || '待补',
      lastProgressAt: text(lastProgress(card || {})) || '待补'
    };
  }

  function summarizeInventory(data, cards) {
    const inventory = data && data.inventory || {};
    const progress = Array.isArray(data && data.progress_cards) ? data.progress_cards.reduce((sum, report) => sum + (Array.isArray(report.tasks) ? report.tasks.length : 0), 0) : 0;
    const historical = Array.isArray(data && data.historical_records) ? data.historical_records : [];
    return {
      boundTaskCount: Number.isFinite(inventory.bound_task_count) ? inventory.bound_task_count : progress,
      historicalUniqueTaskCount: Number.isFinite(inventory.historical_unique_task_count) ? inventory.historical_unique_task_count : new Set(historical.map(row => String(row.role || '') + '\u0000' + String(row.id || ''))).size,
      historicalRecordCount: Number.isFinite(inventory.historical_record_count) ? inventory.historical_record_count : historical.length,
      duplicateBoundRecordCount: Number.isFinite(inventory.duplicate_bound_record_count) ? inventory.duplicate_bound_record_count : 0,
      totalKnownTaskCount: Number.isFinite(inventory.total_known_task_count) ? inventory.total_known_task_count : (Number.isFinite(inventory.bound_task_count) ? inventory.bound_task_count : progress) + (Number.isFinite(inventory.historical_unique_task_count) ? inventory.historical_unique_task_count : 0),
      organizationCardCount: Array.isArray(cards) ? cards.filter(card => card && card._kind === 'organization').length : 0
    };
  }

  return { retainedReview: retainedReview, handoffFor: handoffFor, resolveHandoff: resolveHandoff, laneToggleLabel: laneToggleLabel, LABELS: LABELS, classify: classify, stopKind: stopKind, inferProject: inferProject, analyze: analyze, summarizeInventory: summarizeInventory, lastProgress: lastProgress, isStale: isStale };
}));
