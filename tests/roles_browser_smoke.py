"""Render the real local console with disposable tasks and an isolated browser profile."""
import html
import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

installed=sys.argv[1:]==["--installed"]
root=Path.cwd().resolve() if installed else Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root/"scripts"))
import manage_console as app
import progress_store as store
host=app.console_host
if installed:
    assert Path(sys.executable).resolve().parent==root/"runtime"
    assert host.PAGE.resolve().is_relative_to(root)
    for module in (app,store,host,app.new_task):
        assert Path(module.__file__).resolve().is_relative_to(root)
    print("Installed console browser test",host.HOST_VERSION)
chrome=Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
if not chrome.exists():
    chrome=Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")

probe="""<script>
const check=setInterval(()=>{
 const reports=document.querySelector('#reports');
 if(!reports.querySelector('section'))return;
 clearInterval(check);
 const assert=(ok,key)=>{if(!ok)document.body.dataset.error=key};
 if(innerWidth<=600){
   const stats=document.querySelector('#stats');
   assert(stats.getBoundingClientRect().bottom<innerHeight/2,'stats-position');
   assert(stats.firstChild.offsetTop===stats.lastChild.offsetTop,'stats-row');
 }
 for(const page of ['home','list','system','roles']){
   document.querySelector('[data-page="'+page+'"]').click();
   assert(!document.getElementById(page).hidden,page);
   assert(document.documentElement.scrollWidth<=innerWidth,page+'-overflow');
 }
 for(const label of ['尚未上报','已关联 · 1 项','未关联 · 1 项','已过期或解除绑定 · 2 项'])
    assert(reports.innerText.includes(label),label);
 assert(reports.querySelectorAll('button').length===1,'unsafe links');
 reports.querySelector('button').click();
 const wait=setInterval(()=>{
   if(document.querySelector('#heading').textContent==='A'){
     clearInterval(wait);

     const until=async predicate=>{
       for(let i=0;i<50;i++){
         if(predicate())return;
         await new Promise(resolve=>setTimeout(resolve,30));
       }
       throw Error('timeout '+predicate.toString().slice(0,100))
     };
     (async()=>{
       const panel=el('detail'),box=panel.getBoundingClientRect();
       document.body.dataset.panel=[box.right,innerWidth,box.width,box.height,innerHeight].join(',');
       // DOMRect keeps fractional CSS pixels, innerWidth/Height round to integers.
       const aligned=(a,b)=>Math.abs(a-b)<=0.5001;
       const expectedWidth=innerWidth<=600?innerWidth:innerWidth<=1020?620:740;
       assert(aligned(box.right,innerWidth)&&aligned(box.width,expectedWidth)&&aligned(box.height,innerHeight),'panel-size');
       panel.scrollTop=panel.scrollHeight;
       assert(panel.scrollTop>0&&el('close').getBoundingClientRect().top>=0,'panel-close');
       panel.scrollTop=0;
       assert(el('events').children.length===25&&!el('older').hidden,'first-page');
       assert(el('events').textContent.includes('第 1 版 · 暂停领取')&&el('events').textContent.includes('恢复领取'),'decision');
       assert(!el('events').textContent.includes('private-note'),'note');
       Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async()=>{throw Error('denied')}}});
       await el('copyTask').onclick();
       assert(window.getSelection().toString()==='A'&&el('copyTask').textContent.includes('Ctrl+C'),'copy-fallback');
       let copied;
       navigator.clipboard.writeText=async value=>{copied=value};
       await el('copyTask').onclick();
       assert(copied==='A','copy');
       el('older').click();
       await until(()=>el('events').children.length===27);
       assert(el('older').hidden,'last-page');
       el('reloadDetail').click();
       await until(()=>el('events').children.length===25);
       current.before=1;
       displayTask({detail:{task_id:'A',scope_version:'v1',package_generation:1,history_head:historyHead+1}});
       assert(el('heading').textContent.includes('历史已变化')&&!el('events').children.length,'history-changed');
       el('reloadDetail').click();
       await until(()=>el('events').children.length===25);
       assert(eventTitle({kind:'result_rejected'})==='退回交付'&&eventTitle({kind:'execution_authorization',decision:'cancel'})==='撤销任务','labels');
       el('close').click();
       showDetail('A');
       await until(()=>el('heading').textContent==='A');
       displayTask({detail:{task_id:'A',scope_version:'v2',package_generation:2,status:'result',
         history:[{kind:'result',package_generation:2},{kind:'accepted',package_generation:1}]}});
       assert(el('events').textContent.includes('历史 · 第 1 版 · 验收通过')&&
         el('events').textContent.includes('本轮 · 第 2 版 · 提交交付')&&
         el('fields').querySelector('.guidance').textContent.includes('ReviewTask.cmd'),'historical-acceptance');
       el('close').click();
       await until(()=>!current);
       document.querySelector('[data-page="home"]').click();
       assert(!el('recovery').hidden&&el('recoveryCount').textContent.includes('1 项'),'recovery-count');
       assert(el('heroTitle').textContent==='PAGE-000'&&el('heroInfo').textContent.includes('避免重复执行'),'recovery-focus');
       const tiles=el('strip').children,focusRequest=pending;
       const switchTile=(i,key,j)=>{
         tiles[i].dispatchEvent(new KeyboardEvent('keydown',{key,bubbles:true,cancelable:true}));
         assert(document.activeElement===tiles[j]&&tiles[j].getAttribute('aria-pressed')==='true'&&
           el('heroTitle').textContent===tiles[j].querySelector('strong').textContent&&pending===focusRequest,'focus-'+key);
       };
       switchTile(0,'ArrowRight',1);
       switchTile(1,'End',tiles.length-1);
       switchTile(tiles.length-1,'ArrowRight',0);
       switchTile(0,'ArrowLeft',tiles.length-1);
       switchTile(tiles.length-1,'Home',0);
       if(innerWidth<=900&&tiles.length>2){
         switchTile(0,'ArrowDown',2);
         switchTile(2,'ArrowUp',0);
       }
       switchTile(0,'ArrowRight',1);
       const selectedTitle=tiles[1].querySelector('strong').textContent;
       el('focusOpen').focus();
       el('focusOpen').click();
       await until(()=>el('heading').textContent===selectedTitle);
       el('close').click();
       await until(()=>!current);
       assert(document.activeElement===el('focusOpen')&&el('heroTitle').textContent===selectedTitle,'focus-return');
       showDetail('C');
       await until(()=>el('heading').textContent==='C');
       for(const id of ['B','A']){
         assert(el('fields').textContent.includes('已验收 0 / 1'),'dependency-count');
         el('fields').querySelector('.dependency').click();
         await until(()=>el('heading').textContent===id);
         assert(el('detail').scrollWidth<=el('detail').clientWidth,'dependency-overflow');
       }
       displayTask({detail:{task_id:'A',scope_version:'v1',package_generation:1,history:[],
         dependencies:['C','missing','A'],dependency_states:[{task_id:'C',status:'submitted'},null,{task_id:'A',status:'submitted'}]}});
       assert(el('fields').textContent.includes('循环依赖')&&el('fields').textContent.includes('未找到')&&!el('fields').querySelector('.dependency'),'dependency-invalid');
       for(const [status,hint] of [['submitted','领取已暂停'],['result','ReviewTask.cmd'],['accepted','本轮已验收'],['recovery_required','核查上次执行结果'],['unknown','状态待核']]){
         displayTask({detail:{task_id:'A',scope_version:'v1',package_generation:1,status,execution_enabled:false,
           history:[1,null].map(package_generation=>({kind:'submitted',package_generation}))}});
         assert(el('fields').querySelector('.guidance').textContent.includes(hint),'guidance-'+status);
         assert(el('events').textContent.includes('本轮 · 第 1 版')&&el('events').textContent.includes('版本未记录'),'generation');
         assert(el('detail').scrollWidth<=el('detail').clientWidth,'guidance-width');
       }
       displayTask({detail:{task_id:'A',scope_version:'v1',package_generation:1,status:'submitted',dependencies:['B'],
         dependency_states:[null],history:[]}});
       assert(el('fields').querySelector('.guidance').textContent.includes('前置任务'),'guidance-dependency');
       displayTask({detail:{task_id:'A',scope_version:'v1',package_generation:2}});
       assert(el('heading').textContent.includes('版本已变化')&&!el('fields').children.length,'dependency-stale');
       for(const id of ['B','C']){
         el('parentTask').click();
         await until(()=>el('heading').textContent===id);
       }
       assert(el('parentTask').hidden,'dependency-root');
       el('close').click();
       await until(()=>!current);
       for(const status of ['result','blocked','recovery_required','submitted','running']){
         const warning={task_id:'WARN',status,authorization_issue:true,execution_enabled:false};
         assert(taskGuidance(warning).includes('授权记录异常')&&!taskGuidance(warning).includes('ReviewTask.cmd'),'warning-'+status);
       }
       const feed=el('activity');
       assert(feed.children.length===2&&feed.firstChild.textContent.includes('验收通过')&&feed.lastChild.textContent.includes('提交交付'),'activity');
       feed.firstChild.click();
       await until(()=>el('heading').textContent==='PAGE-001');
       el('close').click();
       await until(()=>!current);
       el('recovery').click();
       await until(()=>lastQuery.status==='recovery_required');
       assert(el('tasks').textContent.includes('PAGE-000')&&el('tasks').querySelectorAll('time').length===1,'recovery-list');
       document.querySelector('[data-page="home"]').click();
       el('project').value='测试';
       el('project').dispatchEvent(new Event('change'));
       await until(()=>lastQuery.project==='测试');
       assert(el('recovery').hidden,'recovery-project');
       assert(!feed.querySelector('button')&&feed.textContent.includes('暂无'),'activity-project');
       el('stats').querySelector('button').click();
       await until(()=>lastQuery.status==='result');
       assert(!el('list').hidden&&el('project').value==='测试'&&el('state').value==='result','drilldown');
       assert(el('count').textContent.includes('匹配 0'),'zero');
       showDetail('PAGE-000');
       await until(()=>el('heading').textContent.includes('当前项目中未找到'));
       assert(!el('fields').textContent&&!el('events').textContent&&el('copyTask').disabled,'outside-project');
       el('close').click();await until(()=>!current);
       navigate('roles');
       showDetail('PAGE-000');
       await until(()=>el('heading').textContent==='PAGE-000');
       assert(el('fields').textContent.includes('分页'),'global-role-detail');
       el('close').click();await until(()=>!current);
       navigate('list');
       el('project').value='分页';
       el('project').dispatchEvent(new Event('change'));
       await until(()=>lastQuery.project==='分页');
       el('state').value='';
       el('filters').requestSubmit();
       await until(()=>!lastQuery.status&&el('tasks').textContent.includes('PAGE-107'));
       assert(el('tasks').innerText.includes('授权异常'),'authorization-list');
       showDetail('PAGE-107');
       await until(()=>el('heading').textContent==='PAGE-107');
       assert(el('fields').querySelector('.guidance').innerText.includes('授权记录异常')&&
              el('fields').innerText.includes('核对工作库和备份'),'authorization-guidance');
       assert(!el('detail').innerText.includes('PRIVATE-TEST')&&
              !el('detail').innerText.includes('等待负责人领取'),'authorization-private');
       assert(el('detail').scrollWidth<=el('detail').clientWidth,'authorization-width');
       el('close').click();await until(()=>!current);
       navigate('home');
       el('stats').querySelector('button').click();
       await until(()=>lastQuery.status==='result');
       showDetail('PAGE-002');
       await until(()=>el('heading').textContent==='PAGE-002');
       el('fields').querySelector('button').click();
       await until(()=>el('heading').textContent==='A');
       assert(current.project===''&&query.project==='分页','dependency-scope');
       el('parentTask').click();
       await until(()=>el('heading').textContent==='PAGE-002');
       assert(current.project==='分页','parent-scope');
       el('close').click();await until(()=>!current);
       el('project').value='测试';
       el('project').dispatchEvent(new Event('change'));
       await until(()=>lastQuery.project==='测试');
       el('state').value='';
       const draftSeq=pending;
       el('worker').value='x'.repeat(160);
       el('worker').dispatchEvent(new Event('input',{bubbles:true}));
       assert(!el('draftFilters').hidden&&el('draftHint').textContent.includes(labels.result),'draft hint');
       el('undoFilters').click();
       assert(el('draftFilters').hidden&&!el('worker').value&&el('state').value==='result'&&pending===draftSeq,'undo draft');
       el('state').value='';
       el('worker').value='tes';
       el('worker').dispatchEvent(new Event('input',{bubbles:true}));
       el('filters').requestSubmit();
       await until(()=>lastQuery.worker==='tes');
       assert(el('draftFilters').hidden,'draft applied');
       assert(!el('tasks').querySelector('button'),'exact');
       el('worker').value='test';
       el('filters').requestSubmit();
       await until(()=>lastQuery.worker==='test');
       assert(el('tasks').querySelectorAll('time').length===3,'dates');
       const previousTask=el('tasks').querySelector('button');
       el('worker').value='draft';
       el('worker').dispatchEvent(new Event('input',{bubbles:true}));
       el('refresh').click();
       await until(()=>!previousTask.isConnected&&el('tasks').querySelector('button'));
       assert(lastQuery.worker==='test'&&el('worker').value==='draft'&&!el('draftFilters').hidden&&el('draftHint').textContent.includes('「test」'),'refresh preserves draft');
       el('undoFilters').click();
       assert(el('worker').value==='test'&&el('draftFilters').hidden,'restore applied worker');
       assert(document.documentElement.scrollWidth<=innerWidth,'filter-overflow');
       el('showCards').click();
       const board=el('lanes');
       assert(el('tasks').hidden&&!el('cards').hidden&&board.children.length===6,'view');
       assert(document.documentElement.scrollWidth<=innerWidth,'board-overflow');
       assert(board.scrollWidth<=board.clientWidth,'lane-overflow');
       if(innerWidth>1080)assert(board.firstChild.offsetTop===board.lastChild.offsetTop,'six-columns');
       assert(board.querySelectorAll('article').length===3&&el('pageScope').textContent.includes('1 – 3 / 3'),'scope');
       const first=board.querySelector('article'),second=first.nextElementSibling;
       assert(first.querySelector('.up').disabled,'boundary');
       const seq=pending;
       first.querySelector('.down').click();
       assert(second.nextElementSibling===first&&seq===pending,'local-order');
       assert(el('moveStatus').textContent.includes('第 2 位'),'move-position');
       first.querySelector('.open').focus();
       const boardPosition=scrollY;
       first.querySelector('.open').click();
       await until(()=>el('heading').textContent===first.querySelector('strong').textContent);
       el('close').click();
       assert(scrollY===boardPosition&&document.activeElement===first.querySelector('.open'),'board-position');
       assert(!el('cards').hidden&&first.previousElementSibling===second&&el('worker').value==='test','return');
       el('showList').click();
       assert(el('cards').hidden&&!el('tasks').hidden,'list');
       el('range').textContent='26 – 34 / 111';
       const mixed={tasks:['submitted','claimed','running','blocked','result','accepted','cancelled','recovery_required','unknown']
         .map((status,i)=>({task_id:'sample-'+i,status}))};
       renderCards(mixed);
       assert([...board.children].map(n=>n.querySelectorAll('article').length).join()==='2,1,1,1,1,1','groups');
       assert(!el('uncertain').hidden&&el('uncertain').querySelectorAll('article').length===2,'unknown');
       assert(el('pageScope').textContent.includes('26 – 34 / 111'),'partial');
       el('showCards').click();
       const switches=el('laneSwitch'),switchStart=pending;
       assert(!!switches.offsetWidth===(innerWidth<=600),'lane-visibility');
       if(innerWidth<=600){
         assert(switches.children.length===6&&switches.scrollWidth<=switches.clientWidth,'lane-width');
         switches.children[3].click();
         switches.children[3].focus();
         renderCards(mixed);
         assert(document.activeElement===switches.children[3]&&board.children[3].offsetWidth,'lane-refresh');
         renderCards({tasks:mixed.tasks.slice(0,3)});
         assert(board.children[0].offsetWidth&&switches.children[3].disabled,'lane-fallback');
         renderCards(mixed);
         assert(board.children[3].offsetWidth&&document.activeElement===switches.children[3],'lane-return');
         for(const i of [3,2,0]){
           switches.children[i].click();
           assert([...board.children].filter(n=>n.offsetWidth).length===1&&board.children[i].offsetWidth>0&&
             switches.children[i].getAttribute('aria-pressed')==='true'&&el('uncertain').offsetWidth>0&&pending===switchStart,'lane-selection');
         }
       }
       const from=board.querySelector('article'),to=from.nextElementSibling;
       const other=el('uncertain').querySelector('article'),dt=new DataTransfer(),beforeDrag=pending;
       const drag=(node,type,y=0)=>node.dispatchEvent(new DragEvent(type,{dataTransfer:dt,bubbles:true,cancelable:true,clientY:y}));
       drag(from,'dragstart');
       assert(drag(other,'dragover')&&drag(other,'drop')&&from.nextElementSibling===to,'cross-lane-refused');
       drag(to,'dragover',to.getBoundingClientRect().bottom+1);
       assert(to.classList.contains('after'),'drop-marker');
       drag(to,'drop');drag(from,'dragend');
       assert(to.nextElementSibling===from&&from.querySelector('.down').disabled&&pending===beforeDrag,'drag-order');
       assert(!board.querySelector('.dragging,.before,.after')&&dt.getData('text/plain')==='','drag-clean');
       drag(from,'dragstart');drag(to,'dragover',to.getBoundingClientRect().top-1);drag(to,'drop');drag(from,'dragend');
       assert(from.nextElementSibling===to&&from.querySelector('.up').disabled,'drag-before');
       switches.children[3].click();
       el('q').value='unsubmitted';
       el('q').dispatchEvent(new Event('input',{bubbles:true}));
       el('filters').querySelector('[type=reset]').click();
       await until(()=>!lastQuery.worker&&!lastQuery.status&&lastQuery.project==='测试');
       assert(!el('q').value&&!el('worker').value&&!el('state').value&&el('draftFilters').hidden,'reset-fields');
       assert(el('project').value==='测试'&&lastQuery.offset===0&&el('recovery').hidden,'reset-keep-project');
       assert(!feed.querySelector('button')&&feed.textContent.includes('暂无'),'reset-keep-activity');
       el('project').value='';
       el('project').dispatchEvent(new Event('change'));
       await until(()=>!lastQuery.project);
       assert(!el('project').value,'all-projects');
       assert(preferredLane===null,'lane-filter-reset');
       assert(el('uncertain').hidden&&board.querySelectorAll('article').length===25,'clear-board');
       el('showCards').click();
       const seen=new Set();
       for(let offset=0;offset<=100;offset+=25){
         if(offset){
           el('next').focus();el('next').click();
           await until(()=>lastQuery.offset===offset);
           assert(document.activeElement===el('count'),'page-focus');
         }
         assert(el('pageScope').textContent.includes((offset+1)+' – '+Math.min(111,offset+25)+' / 111'),'range');
         const titles=el('cards').querySelectorAll('article strong');
         assert(titles.length===Math.min(25,111-offset),'page-size');
         for(const title of titles)seen.add(title.textContent);
       }
       assert(el('uncertain').textContent.includes('PAGE-000'),'oldest-recovery');
       assert(seen.size===111&&el('next').disabled,'pages');
       el('prev').focus();el('prev').click();el('q').focus();
       await until(()=>lastQuery.offset===75);
       assert(document.activeElement===el('q'),'page-focus-stolen');
       assert(board.querySelectorAll('article').length===25,'prev');
       assert(listRevision?.length===64,'revision');
       render({list_revision:'changed'});
       await until(()=>lastQuery.offset===0);
       assert(el('status').textContent.includes('已返回第一页')&&board.querySelectorAll('article').length===25,'moved');
       const transport=embedded?parent:window, original=transport.fetch;
       transport.fetch=async()=>new Response('{}',{status:503});
       showDetail('A');
       await until(()=>!el('reloadDetail').disabled);
       assert(!el('fields').children.length&&el('diagnostics').textContent.includes('恢复步骤'),'offline-detail');
       assert(el('diagnosticText').textContent.includes('任务库 · 未核实'),'unknown-after-failure');
       transport.fetch=original;
       el('reloadDetail').click();
       await until(()=>el('heading').textContent==='A');
       el('close').click();
       assert(el('status').textContent.includes('总览仍需刷新'),'stale-overview');
       transport.fetch=async()=>new Response('{}',{status:503});
       el('refresh').click();
       await until(()=>el('status').textContent.includes('上次读取'));
       assert(el('status').textContent.includes('上次读取'),'stale');
       el('q').value='PAGE-000';
       el('filters').requestSubmit();
       await until(()=>el('status').textContent.includes('当前筛选未加载'));
       assert(!board.querySelector('article')&&el('next').disabled,'failed-query');
       transport.fetch=original;
       el('refresh').click();
       await until(()=>lastQuery.q==='PAGE-000');
       if(innerWidth<=600){
         assert(el('uncertain').offsetWidth>0&&[...el('laneSwitch').children].every(b=>b.disabled)&&
           ![...board.children].some(n=>n.offsetWidth),'uncertain-only');
       }
       assert(el('cards').querySelectorAll('article').length===1&&el('uncertain').textContent.includes('PAGE-000')&&!el('diagnostics').dataset.failed,'recovered');
       navigate('system');
       el('system').querySelector('details').open=true;
       await el('copyDiagnostics').onclick();
       assert(copied===el('diagnosticText').textContent&&copied.includes('任务库 · 可读取')&&!copied.includes('PAGE-000'),'diagnostic-copy');
       diagnosticSummary({host_version:'SECRET',issues:{workflow:'SECRET',board:'SECRET'}},'部分可用');
       navigator.clipboard.writeText=async()=>{throw Error('denied')};
       await el('copyDiagnostics').onclick();
       const selected=window.getSelection().toString();
       assert(!selected.includes('SECRET')&&selected.includes('任务库 · 读取失败')&&selected.includes('项目关联 · 未核实'),'diagnostic-fallback');
       assert(document.documentElement.scrollWidth<=innerWidth,'diagnostics-overflow');
       if(!embedded){
         let blocked=false;
         addEventListener('securitypolicyviolation',e=>{
           if(e.effectiveDirective==='connect-src'&&e.disposition==='enforce')blocked=true;
         });
         // A second origin on this same machine. Do not send any task data.
         await fetch('http://localhost:'+location.port+'/api/identity',{mode:'no-cors'})
           .then(()=>{throw Error('cross-origin request allowed')},()=>{});
         await until(()=>blocked);
       }
       document.body.dataset.ready='yes';
     })().catch(e=>document.body.dataset.error=e.message);
     document.body.dataset.width=innerWidth;
     document.body.dataset.dpr=devicePixelRatio;
   }
 },100);
},100);
</script>"""
with tempfile.TemporaryDirectory() as tmp:
    home=Path(tmp).resolve()
    var=home/"var"
    board=var/"board"
    board.mkdir(parents=True)
    (var/"config").mkdir()
    app.new_task.Workflow(var/"workflow.sqlite3")
    actor=app.new_task.owner()
    for key in ["A","B","C"]:
        app.new_task.submit(var,dict(task_id=key,project="测试",worker="test",goal="验证",criteria="通过",
            deps={"B":"A","C":"B"}.get(key,""),next="开始",constraints="",inputs=""),actor)
    with patch.object(app.new_task,"owner",return_value=actor):
        for action in ["pause","resume"]*13:
            app.review_task.control(var,app.review_task.control_preview(var,"A"),action,"private-note")
        for i in range(108):
            app.new_task.submit(var,dict(task_id=f"PAGE-{i:03}",project="分页",worker="other",goal="分页验证",
                criteria="通过",deps="A" if i==2 else "",next="开始",constraints="",inputs=""),actor)
    flow=app.new_task.Workflow(var/"workflow.sqlite3")
    key="PAGE-001"
    token=flow.claim("other",task_id=key)["claim_token"]
    flow.start(key,"other",token)
    rel="deliverables/private-document.txt"
    flow.write_artifact(key,"other",token,"v1",1,rel,"PRIVATE-TEST")
    flow.result(key,"other",token,{"scope_version":"v1","summary":"PRIVATE-TEST","artifacts":[{"path":rel}]})
    app.review_task.decide(var,app.review_task.preview(var,key),"accept","PRIVATE-TEST",True)
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(var/"workflow.sqlite3")) as db,db:
        db.execute("""INSERT INTO workflow_events(event_id,task_id,kind,actor,package_generation,created_at,payload)
                      VALUES('invalid-test','PAGE-107','execution_authorization','test',1,1,'PRIVATE-TEST')""")
        db.execute("UPDATE tasks SET status='recovery_required',updated_at=0 WHERE task_id='PAGE-000'")
    roles=[dict(role="设计",thread_id="alpha",desktop_retired=["C"]),dict(role="审核",thread_id="beta")]
    (board/"roles.json").write_text(json.dumps(roles))
    progress=board/"progress"
    page=home/"probe.html"
    page.write_text(host.PAGE.read_text(encoding="utf-8").replace("</html>",probe+"</html>"),encoding="utf-8")
    with patch.multiple(host,HOME=home,PAGE=page),patch.multiple(store,VAR_ROOT=board,CONFIG_PATH=board/"roles.json",
            PROGRESS_ROOT=progress,REPORTS_ROOT=progress/"reports",STATE_PATH=progress/"current.json",LOCK_PATH=progress/".store.lock"):
        store.submit_report(dict(schema_version=1,role="设计",thread_id="alpha",report_id="R",
            reported_at="2026-12-17T01:00:00Z",tasks=[dict(id=k,scope_version="v1",
            package_generation=2 if k=="B" else 1,progress="PRIVATE-TEST",extra={"payload":"SECRET"},
            evidence=[dict(label="记录",path="SECRET-path")]) for k in ["A","B","C","D"]]))
        result=host.overview(limit=1)
        assert "PRIVATE-TEST" not in json.dumps(result) and "private-document" not in json.dumps(result)
        assert [e["kind"] for e in result["activity"]]==["accepted","result"]
        assert [t["link"] for t in result["reports"][0]["entries"]]==["linked","stale","stale","unlinked"]
        with host.LocalServer(("127.0.0.1",0),host.Console) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                standalone=page.read_text(encoding="utf-8")
                with closing(http.client.HTTPConnection(*server.server_address,timeout=3)) as conn:
                    conn.request("GET","/api/board")
                    payload=conn.getresponse().read()
                    assert b"SECRET" not in payload and b"thread_id" not in payload
                    items=json.loads(payload)["progress_cards"][0]["tasks"]
                    assert len({item["board_key"] for item in items})==4
                    assert items[0]["progress"]=="PRIVATE-TEST" and items[0]["evidence"][0]["restricted"]
                    assert "SECRET-path" in json.dumps(store.board_progress())
                board_dom=subprocess.run([chrome,"--headless","--disable-gpu","--no-first-run","--disable-background-networking",
                    "--user-data-dir="+str(home/"profile"),"--virtual-time-budget=5000","--dump-dom",
                    f"http://127.0.0.1:{server.server_port}/index.html"],capture_output=True,timeout=25,check=True)
                assert "岗位进度已加载" in board_dom.stdout.decode("utf-8"), "read-only board failed"
                for width,scale in ((420,1),(960,1),(1280,1),(360,1),(320,1),
                                    (960,1.25),(360,1.5),(320,2),(280,2)):
                    if width>360:
                        page.write_text(standalone,encoding="utf-8")
                    if width<=360:
                        src=standalone.replace("document.body.dataset","parent.document.body.dataset")
                        page.write_text("""<!DOCTYPE html><meta charset="utf-8"><body><script>
                        addEventListener('message',async e=>{
                          const m=e.data;
                          let result={};
                          if(m.method==='tools/call'){
                            const data=await fetch('/api/console?'+new URLSearchParams(m.params.arguments));
                            if(data.ok)result={structuredContent:await data.json()};
                          }else if(m.method!=='ui/initialize')return;
                          e.source.postMessage({id:m.id,jsonrpc:'2.0',result},'*');
                        });
                        </script><iframe height="790" width="%d" srcdoc="%s"></iframe>"""%(width,html.escape(src)),encoding="utf-8")
                    output=subprocess.run([chrome,"--headless","--disable-gpu","--no-first-run","--disable-background-networking",
                      "--user-data-dir="+str(home/"profile"),f"--force-device-scale-factor={scale}",f"--window-size={width},850","--virtual-time-budget=9000",
                      "--dump-dom",f"http://127.0.0.1:{server.server_port}/"],capture_output=True,timeout=25,check=True)
                    dom=output.stdout.decode("utf-8")
                    line=dom.partition("<body")[2].partition(">")[0]
                    print(line)
                    assert f'data-dpr="{scale}"' in line
                    if width<=360:
                        assert f'data-width="{width}"' in line
                    assert 'data-ready="yes"' in line and "data-error" not in line
            finally:
                server.shutdown()
