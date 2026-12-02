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
