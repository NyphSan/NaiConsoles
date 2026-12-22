'use strict';
const assert = require('node:assert/strict');
const state = require('../board-state.js');
const cases = [
  [{state:'待开始'}, 'not_started'],
  [{state:'进行中', actual_action:'已实现筛选控件'}, 'running'],
  [{state:'等待条件', blocker:'等待合成数据'}, 'blocked'],
  [{state:'已交付', progress:'结果已提交', acceptance:{state:'未验收'}}, 'review'],
  [{state:'已完成', source_class:'board_review', acceptance:{state:'已验收', acceptor:'示例验收者', evidence:['合成记录']}, progress:'交付完成'}, 'completed'],
  [{state:'进行中', explicitly_stopped:true, stop_type:'暂停', progress:'暂停前进度'}, 'stopped'],
  [{state:'未知'}, 'unknown']
];
for (const [card, expected] of cases) assert.equal(state.classify(card).id, expected);
assert.equal(state.inferProject({project:'Project Alpha'}).id, 'Project Alpha');
assert.equal(state.inferProject({id:'DEMO-1'}).id, 'unknown');
process.stdout.write(`board-state: ${cases.length} categories and generic project inference passed\n`);

(function () {
'use strict';
const assert = require('node:assert/strict');
const state = require('../board-state.js');

const data = {
  inventory: {bound_task_count: 12, historical_unique_task_count: 2, historical_record_count: 7, duplicate_bound_record_count: 5, total_known_task_count: 14},
  progress_cards: [{tasks: [{id: 'SAFE-1'}]}],
  historical_records: [{role: 'old-role', id: 'SAFE-OLD'}, {role: 'old-role', id: 'SAFE-OLD'}]
};
const cards = [{_kind: 'organization'}, {_kind: 'organization'}, {_kind: 'progress'}];
assert.deepEqual(state.summarizeInventory(data, cards), {
  boundTaskCount: 12, historicalUniqueTaskCount: 2, historicalRecordCount: 7, duplicateBoundRecordCount: 5, totalKnownTaskCount: 14, organizationCardCount: 2
});
assert.deepEqual(state.summarizeInventory({progress_cards: [{tasks: [{id: 'X'}]}], historical_records: []}, []), {
  boundTaskCount: 1, historicalUniqueTaskCount: 0, historicalRecordCount: 0, duplicateBoundRecordCount: 0, totalKnownTaskCount: 1, organizationCardCount: 0
});

const matchingAcceptance = {state:'已验收', scope:'fixture-scope', acceptor:'fixture-acceptor', evidence:['fixture-evidence']};
const acceptedCurrent = {state:'已完成', source_class:'role_self_report', acceptance:{...matchingAcceptance}, acceptance_review:{...matchingAcceptance}, progress:'结果已交付'};
assert.equal(state.classify(acceptedCurrent).id, 'completed');
assert.equal(state.classify({...acceptedCurrent, explicitly_stopped:true}).id, 'stopped');
assert.equal(state.classify({...acceptedCurrent, acceptance_review:undefined}).id, 'unknown');
process.stdout.write('inventory summary and retained-review classification passed\n');

assert.equal(state.classify({...acceptedCurrent, acceptance:{state:'未验收'}}).id, 'review');
for (const key of ['scope','acceptor','evidence']) {
 const changed = {...acceptedCurrent.acceptance, [key]:key === 'evidence' ? ['different-evidence'] : 'different'};
 assert.equal(state.classify({...acceptedCurrent, acceptance:changed}).id, 'unknown');
}

const handoff = {summary:'Continue the accepted stage', task_ids:['FIXTURE-NEXT', 'MISSING-NEXT']};
const sourceCard = {...acceptedCurrent, acceptance_review:{...matchingAcceptance, handoff}};
const linkedTask = {_kind:'progress', id:'FIXTURE-NEXT', role:'fixture-worker', state:'进行中', actual_action:'已读取任务包', next:'继续实地验证'};
assert.deepEqual(state.handoffFor(sourceCard), handoff);
assert.equal(state.handoffFor({...sourceCard, handoff:{summary:'untrusted', task_ids:['FORGED']}}).summary, handoff.summary);
assert.equal(state.handoffFor({...sourceCard, acceptance:{...matchingAcceptance, scope:'changed'}}), null);
assert.equal(state.handoffFor({...sourceCard, explicitly_stopped:true}), null);
assert.equal(state.handoffFor({...sourceCard, _kind:'history'}), null);
assert.equal(state.handoffFor({source_class:'role_self_report', handoff}), null);
assert.deepEqual(state.handoffFor({source_class:'board_review', handoff}), handoff);
let resolved = state.resolveHandoff(sourceCard, [linkedTask]);
assert.equal(resolved.links[0].matches[0].category.id, 'running');
assert.equal(resolved.links[0].matches[0].next, '继续实地验证');
assert.equal(resolved.links[1].matches.length, 0);
linkedTask.state = '已完成'; linkedTask.acceptance = {...matchingAcceptance}; linkedTask.source_class = 'board_review'; linkedTask.next = '等待主控验收';
resolved = state.resolveHandoff(sourceCard, [linkedTask]);
assert.equal(resolved.links[0].matches[0].category.id, 'completed');
assert.equal(resolved.links[0].matches[0].next, '等待主控验收');
assert.equal(state.laneToggleLabel(true, 29), '展开 · 显示 29');
assert.equal(state.laneToggleLabel(false, 29), '折叠 · 隐藏 29');

}());

(function () {
 const assert = require('node:assert/strict');
 const state = require('../board-state.js');
 const accepted = {state:'已验收', scope:'phase', acceptor:'fixture-owner', evidence:['fixture-proof']};
 const parent = {_kind:'progress', id:'FIXTURE-PREVIOUS', state:'已完成', source_class:'board_review', acceptance:accepted, handoff:{summary:'Continues in current phase',task_ids:['FIXTURE-NEXT']}};
 const child = {_kind:'progress', id:'FIXTURE-NEXT', state:'已完成', source_class:'board_review', acceptance:accepted, next:'old generic wait',handoff:{summary:'Owner product review pending',task_ids:[]}};
 assert.equal(state.resolveHandoff(parent,[child]).links[0].matches[0].next, 'Owner product review pending');
}());
for (const flag of ['authorized','can_continue']) {
  const card = {state:'进行中', actual_action:'已实现筛选控件', execution_authorization:{decision:'pause',[flag]:false}};
  assert.equal(state.classify(card).id,'stopped');
}
