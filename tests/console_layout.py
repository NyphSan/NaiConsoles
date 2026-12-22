"""Capture desktop and embedded console layouts using synthetic read-only data."""
from pathlib import Path
import html
import json
import subprocess
import sys
import tempfile

root=Path(__file__).resolve().parents[1]
chrome=Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
if not chrome.exists():
    chrome=Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
out=Path(sys.argv[1]).resolve()
out.mkdir(exist_ok=True)
tasks=[dict(task_id=name,worker=worker,status=status,project="城市样区",updated_at=1797442500)
       for name,worker,status in [
           ("CITY-024","模型检查","result"),("CITY-018","场景整合","blocked"),
           ("CITY-031","材质检查","running"),("CITY-009","交付复核","accepted")]]
data=dict(tasks=tasks,focus=tasks,health="ok",issues={},projects={"城市样区":4},total=4,
          activity=[dict(t,kind=t["status"],package_generation=1,created_at=t["updated_at"])
                    for t in tasks if t["status"] in ("result","accepted")],
          observed_at="2026-12-17T02:00:00+08:00",distribution={t["status"]:1 for t in tasks},
          status_counts={t["status"]:1 for t in tasks},reports=[],role_count=0)
ui="plugins/nai-sidebar-preview/"
if len(sys.argv)>2:
    import zipfile
    with zipfile.ZipFile(sys.argv[2]) as archive:
        source=archive.read(ui+"ui/index.html").decode("utf8")
        data["host_version"]=json.loads(archive.read(ui+"plugin.json"))["version"]
else:
    source=(root/ui/"ui/index.html").read_text(encoding="utf8")
    data["host_version"]=json.loads((root/ui/"plugin.json").read_bytes())["version"]
print("Reviewing",data["host_version"])
with tempfile.TemporaryDirectory() as folder:
    temp=Path(folder)
    for mode,width,height in [("project",320,800),("medium",768,800),("threshold",601,800),("split",480,800),("warning",320,800),("long",320,800),("wide",1200,800),("desktop",1200,800),("embedded",360,800),("board",1200,800),("system",1200,900),("compact",320,800),("detail",320,800),
                              ("roles",360,800),("empty",360,800),("offline",360,800),
                              ("degraded",360,800),("list",360,800),("plugins",320,800)]:
        page=temp/"layout.html"
        payload=json.dumps(data,ensure_ascii=False)
        markup_source=source
        if mode=="warning":
            focus=[dict(tasks[0],authorization_issue=True,execution_enabled=False),*tasks[1:]]
            payload=json.dumps(dict(data,focus=focus,tasks=focus),ensure_ascii=False)
        if mode=="roles":
            entries=[dict(task_id=t["task_id"],link=k) for t,k in zip(tasks,("linked","unlinked","stale"))]
            report=dict(role="模型检查",reported=True,reported_at=1797442500,entries=entries)
            payload=json.dumps(dict(data,role_count=1,reports=[report]),ensure_ascii=False)
        if mode=="empty":
            payload=json.dumps(dict(data,total=0,focus=[],tasks=[],projects={},activity=[],distribution={},status_counts={}))
        if mode=="degraded":
            payload=json.dumps(dict(data,health="degraded",issues={"board":"岗位报告暂不可用"}),ensure_ascii=False)
        if mode in ("long","wide"):
            ids=["CITY-024-"+"BUILDING-"*7+suffix for suffix in ("0001","0002","0003","0004")]
            focus=[dict(task,task_id=key) for task,key in zip(tasks,ids)]
            payload=json.dumps(dict(data,focus=focus),ensure_ascii=False)
        if mode=="compact":
            markup_source=source.replace("</html>","<script>setTimeout(()=>{navigate('list');switchView(true);el('laneSwitch').children[3].click()},500)</script></html>")
        if mode=="detail":
            key="CITY-024-"+"BUILDING-"*8+"A"
            item=dict(tasks[0],task_id=key,scope_version="v2",package_generation=2,history=[],acceptor="项目复核")
            payload=json.dumps(dict(data,detail=item),ensure_ascii=False)
            markup_source=source.replace("</html>","<script>setTimeout(()=>showDetail('"+key+"'),500)</script></html>")
        if mode=="project":
            label="城市样区-"+"NORTH-"*8+"002"
            items=[dict(t,project=label) for t in tasks]
            payload=json.dumps(dict(data,projects={label:4},focus=items,tasks=items),ensure_ascii=False)
            markup_source=source.replace("</html>","<script>setTimeout(()=>{el('project').selectedIndex=1;el('project').onchange()},500)</script></html>")
        if width<=768:
            if mode=="plugins":
                markup_source=source.replace("</html>","""<script>setTimeout(()=>
                    document.querySelector('nav [data-page="plugins"]').click(),500)</script></html>""")
            if mode in ("roles","list"):
                markup_source=source.replace("</html>",f"<script>setTimeout(()=>navigate('{mode}'),500)</script></html>")
            if mode=="offline":
                markup_source=source.replace("</html>","<script>setTimeout(()=>el('refresh').click(),500)</script></html>")

            markup="""<!doctype html><meta charset="utf-8"><style>body{margin:0;background:#aaa}iframe{border:none;display:block}</style>
<script>let requests=0;
addEventListener('message',e=>{
const m=e.data;if(!m.id)return;
if(m.method==="ui/open-link"){document.body.dataset.opened=m.params.url;return}
if(m.method==="tools/call" && m.params.arguments?.plugin==="art-review"){
  const row={title:"建筑设计 · 立面方案",id:"facade-v2",available:8,total:9,accepted:4,passed:2};
  const art_review={state:"online",collections:[row]};
  e.source.postMessage({jsonrpc:"2.0",id:m.id,result:{structuredContent:{art_review}}},"*");
  return;
}
if(m.method==='tools/call' && ++requests===2 && %s){
  e.source.postMessage({jsonrpc:'2.0',id:m.id,error:{code:-32603,message:'private-error-marker'}},'*');
  return;
}
e.source.postMessage({jsonrpc:'2.0',id:m.id,result:{structuredContent:%s}},'*')
})</script><iframe width="%d" height="%d" srcdoc="%s"></iframe>"""%(json.dumps(mode=="offline"),payload,width,height,html.escape(markup_source))
        else:
            mock="window.fetch=async()=>({ok:true,json:async()=>("+payload+")});"
            markup=source.replace("<script>","<script>"+mock,1)
            if mode=="board":
                markup=markup.replace("</html>","<script>navigate('list');switchView(true)</script></html>")
            if mode=="desktop":
                markup=markup.replace("</html>","<script>el('theme').click()</script></html>")
            if mode=="system":
                markup=markup.replace("</html>","<script>navigate('system');el('system').querySelector('details').open=true</script></html>")
        if mode=="plugins":
            markup+="""<script>setTimeout(()=>{
              const d=document.querySelector("iframe").contentDocument;
              if(d.getElementById("plugins").hidden ||
                 !d.getElementById("artGuide").innerText.includes("含历史版本") ||
                 [...d.querySelectorAll("#artSets strong")].map(e=>e.innerText).join(",")!=="8 / 9,4,2")return;
              d.querySelector("#artSets button").click();
            },1200)</script>"""
        if mode=="warning":
            markup+="""<script>setTimeout(()=>{
              const doc=document.querySelector("iframe").contentDocument;
              const info=doc.getElementById("heroInfo").innerText;
              if(info.includes("核对工作库和备份") && !info.includes("核对交付原件") &&
                 doc.getElementById("priority").innerText.includes("授权异常") &&
                 doc.documentElement.scrollWidth<=320)document.body.dataset.warning="passed";
            },1000)</script>"""
        if width<=768:
            markup+="""<script>setTimeout(()=>{
              const doc=document.querySelector("iframe").contentDocument;
              const status=doc.getElementById("status").innerText;
              const project=doc.getElementById("project");
              if(!status.includes("上次读取成功") && !status.includes("显示旧数据") && !status.includes("部分数据不可用"))return;
              if(%s && (!status.includes("显示旧数据") || !status.includes("重新打开") ||
                 doc.body.innerText.includes("private-error-marker")))return;
              if(%s && (!project.value.endsWith("002") || project.title!==project.value))return;
              if(doc.documentElement.clientWidth>=580 && doc.getElementById('stats').getBoundingClientRect().bottom>800)return;
              if(doc.documentElement.scrollWidth<=doc.documentElement.clientWidth)document.body.dataset.layout="ok";
            },1500)</script>"""%(json.dumps(mode=="offline"),json.dumps(mode=="project"))
        if mode in ("desktop","board","system"):
            markup+="""<script>setTimeout(()=>{
              const mode=%s;
              const visible=e=>e && e.getBoundingClientRect().width>0 &&
                e.getBoundingClientRect().height>0;
              const byId=id=>document.getElementById(id);
              if(document.documentElement.scrollWidth>document.documentElement.clientWidth ||
                !byId("status").innerText.includes("上次读取成功"))return;
              if(mode==="desktop" && (document.documentElement.dataset.theme!=="light" || !visible(byId("stats")) ||
                 !byId("heroTitle").innerText.includes("CITY-024")))return;
              if(mode==="board" && (document.documentElement.dataset.theme!=="dark" ||
                 !visible(byId("lanes")) || !byId("lanes").innerText.includes("CITY-024")))return;
              if(mode==="system" && (!visible(byId("diagnostics")) ||
                 !document.querySelector("#system details[open]") ||
                 !byId("diagnostics").innerText.includes(%s)))return;
              document.body.dataset.layout="ok";
            },1500)</script>"""%(json.dumps(mode),json.dumps(data["host_version"]))
        if mode=="embedded":
            # Fixed CSS widths exercise both sides of each responsive breakpoint.
            widths=(320,360,480,600,601,768,900,901,1024,1200)
            shell,frame=markup.split("<iframe ",1)
            frames="".join("<iframe "+frame.replace('width="360"',f'width="{w}"',1) for w in widths)
            probe="""<script>setTimeout(()=>{
              const checks=[];
              for(const frame of document.querySelectorAll("iframe")){
                const d=frame.contentDocument, width=frame.clientWidth;
                const buttons=[...d.querySelectorAll("body>header button"),d.getElementById("refresh")];
                const boxes=buttons.map(b=>b.getBoundingClientRect());
                let error="";
                if(buttons.length!==8 || !d.querySelector('nav [data-page="plugins"]') ||
                   !d.querySelector("nav [aria-current=page]") ||
                   !d.getElementById("heroTitle").innerText.includes("CITY-024"))error="load";
                if(d.documentElement.scrollWidth>d.documentElement.clientWidth)error="overflow";
                boxes.forEach((b,i)=>{
                  if(!b.width||!b.height||b.left<0||b.right>d.documentElement.clientWidth||
                     !buttons[i].contains(d.elementFromPoint(b.x+b.width/2,b.y+b.height/2)))error="hit"+i;
                  for(const a of boxes.slice(0,i))
                    if(a.left<b.right&&b.left<a.right&&a.top<b.bottom&&b.top<a.bottom)error="overlap"+i;
                });
                checks.push([width,error]);
              }
              document.body.dataset.scalecheck=JSON.stringify([devicePixelRatio,checks]);
            },1600)</script>"""
            page.write_text(shell+frames+probe,encoding="utf8")
            for factor in (1,1.25,1.5,2):
                result=subprocess.run([chrome,"--headless","--disable-gpu","--disable-background-networking",
                    "--user-data-dir="+str(temp/"profile"),f"--force-device-scale-factor={factor}",
                    "--window-size=1280,900","--virtual-time-budget=2200","--dump-dom",page.as_uri()],
                    capture_output=True,check=True,timeout=30)
                report=result.stdout.decode().split('data-scalecheck="',1)[1].split('"',1)[0]
                ratio,checks=json.loads(html.unescape(report))
                print("DPR",ratio,checks,flush=True)
                assert ratio==factor and checks==[[w,""] for w in widths],checks
        page.write_text(markup,encoding="utf8")
        subprocess.run([chrome,"--headless","--no-first-run","--disable-background-networking",
            "--disable-gpu","--user-data-dir="+str(temp/"profile"),"--force-device-scale-factor=1",
            f"--window-size={width},{height}","--virtual-time-budget=2000",
            "--screenshot="+str(out/(mode+".png")),page.as_uri()],capture_output=True,check=True,timeout=25)

        if mode!="wide":
            result=subprocess.run([chrome,"--headless","--disable-gpu","--disable-background-networking",
                "--user-data-dir="+str(temp/"profile"),f"--window-size={width},{height}","--virtual-time-budget=2000","--dump-dom",page.as_uri()],
                capture_output=True,check=True,timeout=25)
            if b'data-layout="ok"' not in result.stdout:
                raise AssertionError("Layout or state failed: "+mode)
            if mode=="warning":
                assert b'data-warning="passed"' in result.stdout
            if mode=="plugins":
                assert b'data-opened="http://127.0.0.1:4317/?collection=facade-v2"' in result.stdout
        if mode=="wide":
            probe='''<script>setTimeout(()=>{
              const ids=['CITY-024-ALPHA-RELEASE-0001','CITY-024-BRAVO-RELEASE-0001','CITY-024-CHARLIE-RELEASE-0002'];
              workspace({focus:ids.map(task_id=>({task_id,status:'result'})),activity:[],distribution:{},tasks:[],issues:{}});
              const cards=el('strip').children;
              for(const [i,id] of ids.entries()){
                cards[i].click();
                const label=cards[i].querySelector('strong').textContent;
                if((i<2?label!==id:label!=='CITY-024…EASE-0002')||el('heroTitle').textContent!==id||
                   !cards[i].getAttribute('aria-label').endsWith(id))return;
              }
              document.body.dataset.idcheck='passed'
            },500)</script>'''
            page.write_text(markup.replace('</html>',probe+'</html>'),encoding='utf8')
            result=subprocess.run([chrome,'--headless','--disable-gpu','--disable-background-networking',
                '--user-data-dir='+str(temp/'profile'),'--virtual-time-budget=2000','--dump-dom',page.as_uri()],
                capture_output=True,check=True,timeout=25)
            if b'data-idcheck="passed"' not in result.stdout:
                raise AssertionError('ambiguous ID or incorrect focus selection')

# Single-file visual review for designers. Only include the named synthetic captures.
import base64
import struct

groups = [
    ("工作台", [("desktop","桌面概览"),("medium","中等宽度"),("threshold","双栏起点"),
               ("split","分屏"),("embedded","窄侧栏"),("empty","首次使用")]),
    ("任务与岗位", [("board","深色看板"),("compact","单列看板"),("list","任务查询"),
                  ("detail","任务详情"),("roles","岗位关联"),("plugins","美术审核插件"),("system","系统诊断")]),
    ("异常与长文本", [("warning","授权异常"),("offline","宿主读取失败"),("degraded","岗位报告不可用"),
                    ("project","长项目名"),("long","长任务编号"),("wide","桌面长编号")])
]
version=html.escape(data["host_version"])
parts=["""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>奈主控台 · 界面复核</title><style>
body{margin:32px auto;padding:0 4vw;max-width:1280px;background:#f4f5f6;color:#202426;font:15px/1.6 'Microsoft YaHei',sans-serif}
a{color:#006a62;margin-right:18px}h2{margin:48px 0 12px;border-top:1px solid;padding-top:16px}
section{display:flex;flex-wrap:wrap;gap:20px;align-items:flex-start}
figure{margin:0;max-width:100%}figcaption{display:flex;justify-content:space-between;padding:8px 0}
img{display:block;max-width:100%;height:auto;outline:1px solid #ddd}small{color:#565e62}</style>
<h1>奈主控台 · """+version+"""</h1><p>Windows 界面复核 · 19 个视图 · Chrome 模拟宿主与独立页面 · 合成数据</p>
<p>截图只展示首屏。实际登录客户端、系统缩放和操作手感需另行验收。</p>"""]
for i,(title,_) in enumerate(groups):
    parts.append(f'<a href="#g{i}">{title}</a>')
for i,(title,entries) in enumerate(groups):
    parts.append(f'<h2 id="g{i}">{title}</h2><section>')
    for name,label in entries:
        raw=(out/(name+".png")).read_bytes()
        w,h=struct.unpack(">II",raw[16:24])
        encoded=base64.b64encode(raw).decode("ascii")
        parts.append(f'<figure><figcaption>{label}<small>{w} × {h}</small></figcaption>'
                     f'<img alt="{label}" src="data:image/png;base64,{encoded}"></figure>')
    parts.append("</section>")
(out/"review.html").write_text("".join(parts)+"</html>",encoding="utf8")
