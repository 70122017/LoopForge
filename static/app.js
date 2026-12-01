var titles={dashboard:["Optimization workspace","平台总览"],create:["Configure run","创建优化任务"],monitor:["Live orchestration","Loop 运行监控"],candidates:["Pareto frontier","候选版本对比"],report:["Explainable outcome","优化分析报告"]};
var navBtns=document.querySelectorAll("[data-view]");
function go(id){
  if(document.querySelector(".view.active")&&document.querySelector(".view.active").id===id)return;
  document.querySelectorAll(".view").forEach(function(v){v.classList.remove("active");});
  document.getElementById(id).classList.add("active");
  navBtns.forEach(function(b){b.classList.remove("active");if(b.getAttribute("data-view")===id)b.classList.add("active");});
  document.getElementById("eyebrow").textContent=titles[id][0];
  document.getElementById("title").textContent=titles[id][1];
  window.scrollTo({top:0});
  if(id==="monitor")loadRuns();
  if(id==="candidates")loadCandidates();
  if(id==="report")loadReport();
}
navBtns.forEach(function(b){b.onclick=function(){go(b.getAttribute("data-view"));};});
document.querySelectorAll("[data-go]").forEach(function(b){b.onclick=function(){go(b.getAttribute("data-go"));};});

var currentRunId=null;
var pollTimer=null;
var currentDirection="balanced";

// 解析「问题 | 答案」：兼容全角｜（中文输入法常见），返回 [{question, expected_answer}]
function parseCases(text){
  var t=String(text||"").replace(/[\uFF5C\u2502\u2503\u00A6]/g,"|");
  return t.split("\n").map(function(l){return l.trim();})
    .filter(function(l){return l.indexOf("|")>-1;})
    .map(function(l){var p=l.split("|");var q=(p[0]||"").trim(),a=(p[1]||"").trim();return q&&a?{question:q,expected_answer:a}:null;})
    .filter(Boolean);
}

document.getElementById("runBtn").onclick=function(){
  var tc=parseCases(document.getElementById("cases").value);
  if(tc.length===0){setMsg("createMsg","<span style=color:var(--red)>请至少填一条有效用例，每行「问题 | 答案」，用英文竖线 | 分隔（中文全角｜也会自动识别）</span>");return;}
  var wsum=parseInt(document.getElementById("wAccuracy").value||0)+parseInt(document.getElementById("wLatency").value||0)+parseInt(document.getElementById("wToken").value||0);
  if(wsum!==100){setMsg("createMsg","<span style=color:var(--red)>权重占比总和需为 100%（当前 "+wsum+"%）</span>");return;}
  var payload={project_name:document.getElementById("projectName").value.trim(),task_name:document.getElementById("taskName").value.trim(),artifact_type:"prompt",optimization_goal:document.getElementById("goal").value.trim(),prompt_content:document.getElementById("prompt").value.trim(),test_cases:tc,max_rounds:parseInt(document.getElementById("maxRounds").value)||3,max_candidates_per_round:4,adapter_type:"llm_classifier",failure_rate:0.3,accuracy_weight:parseInt(document.getElementById("wAccuracy").value)||0,latency_weight:parseInt(document.getElementById("wLatency").value)||0,token_weight:parseInt(document.getElementById("wToken").value)||0,llm:{provider:"openai",model_name:document.getElementById("modelName").value.trim(),api_base:document.getElementById("apiUrl").value.trim(),api_key:document.getElementById("apiKey").value.trim()},test_llm:{provider:"openai",model_name:document.getElementById("testModelName").value.trim(),api_base:document.getElementById("testApiUrl").value.trim(),api_key:document.getElementById("testApiKey").value.trim()}};
  var btn=document.getElementById("runBtn");btn.disabled=true;btn.textContent="⏳ 创建中...";
  setMsg("createMsg","<span style=color:var(--cyan)>正在创建任务...</span>");
  fetch("/api/optimization/run",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)}).then(function(r){return r.json();}).then(function(data){
    if(data.error){setMsg("createMsg","<span style=color:var(--red)>"+data.error+"</span>");btn.disabled=false;btn.textContent="▶ 创建并开始优化";return;}
    currentRunId=data.run_id;try{localStorage.setItem("loopforge_run",String(data.run_id));}catch(e){}
    setMsg("createMsg","<span style=color:var(--green)>任务已启动！Run #"+data.run_id+"</span>");
    go("monitor");selectRun(data.run_id);
  }).catch(function(e){setMsg("createMsg","<span style=color:var(--red)>失败："+e.message+"</span>");btn.disabled=false;btn.textContent="▶ 创建并开始优化";});
};

function setMsg(el,h,c){var d=document.getElementById(el);d.innerHTML=h;if(c)d.style.color=c;}

// 优化方向选择
// 权重滑块
function updateWeights(){
  var a=parseInt(document.getElementById("wAccuracy").value)||0;
  var l=parseInt(document.getElementById("wLatency").value)||0;
  var t=parseInt(document.getElementById("wToken").value)||0;
  document.getElementById("vAccuracy").textContent=a+"%";
  document.getElementById("vLatency").textContent=l+"%";
  document.getElementById("vToken").textContent=t+"%";
  var total=a+l+t;
  var el=document.getElementById("wTotal");
  el.textContent=total+"%";
  el.style.color=total===100?"var(--green)":"var(--red)";
}
document.getElementById("wAccuracy").oninput=updateWeights;
document.getElementById("wLatency").oninput=updateWeights;
document.getElementById("wToken").oninput=updateWeights;
updateWeights();

// 上传用例文件
document.getElementById("uploadBtn").onclick=function(){document.getElementById("fileInput").click();};
document.getElementById("fileInput").onchange=function(e){
  var file=e.target.files[0];
  if(!file)return;
  var reader=new FileReader();
  reader.onload=function(ev){
    var text=ev.target.result||"";
    var ta=document.getElementById("cases");
    var cur=ta.value.trim();
    ta.value=cur?(cur+"\n"+text.trim()):text.trim();
    setMsg("createMsg","<span style=color:var(--green)>已导入文件用例，共 "+(text.trim()?text.trim().split("\n").length:0)+" 行</span>");
  };
  reader.readAsText(file,"utf-8");
};

// AI 生成用例
document.getElementById("genCasesBtn").onclick=function(){
  var seeds=parseCases(document.getElementById("cases").value);
  if(seeds.length===0){setMsg("createMsg","<span style=color:var(--red)>请先填至少一条种子用例，每行「问题 | 答案」</span>");return;}
  var btn=document.getElementById("genCasesBtn");btn.disabled=true;btn.textContent="生成中...";
  var payload={test_cases:seeds,count:6,llm:{provider:"openai",model_name:document.getElementById("modelName").value.trim(),api_base:document.getElementById("apiUrl").value.trim(),api_key:document.getElementById("apiKey").value.trim()}};
  fetch("/api/optimization/generate-cases",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)}).then(function(r){return r.json();}).then(function(d){
    btn.disabled=false;btn.textContent="✨ AI 生成用例";
    if(d.error){setMsg("createMsg","<span style=color:var(--red)>"+d.error+"</span>");return;}
    var ta=document.getElementById("cases");
    var newlines=(d.cases||[]).map(function(c){return c.question+" | "+c.expected_answer;});
    if(newlines.length===0){setMsg("createMsg","<span style=color:var(--yellow)>AI 未生成有效用例，请重试</span>");return;}
    ta.value=ta.value.trim()+"\n"+newlines.join("\n");
    setMsg("createMsg","<span style=color:var(--green)>AI 生成了 "+newlines.length+" 条用例，已追加</span>");
  }).catch(function(e){btn.disabled=false;btn.textContent="✨ AI 生成用例";setMsg("createMsg","<span style=color:var(--red)>生成失败："+e.message+"</span>");});
};

document.getElementById("refreshRuns").onclick=loadRuns;
var runFilter="all";
document.querySelectorAll("[data-filter]").forEach(function(b){b.onclick=function(){runFilter=b.getAttribute("data-filter");document.querySelectorAll("[data-filter]").forEach(function(x){x.classList.remove("active");});b.classList.add("active");loadRuns();};});

function loadRuns(){
  fetch("/api/runs").then(function(r){return r.json();}).then(function(list){
    var box=document.getElementById("runList");
    document.getElementById("runCount").textContent="共 "+(list?list.length:0)+" 个";
    var filtered=list||[];
    if(runFilter==="running")filtered=filtered.filter(function(r){return r.phase!=="completed"&&r.phase!=="failed";});
    else if(runFilter==="completed")filtered=filtered.filter(function(r){return r.phase==="completed";});
    else if(runFilter==="failed")filtered=filtered.filter(function(r){return r.phase==="failed";});
    if(!filtered.length){box.innerHTML="<p class=muted>暂无匹配的运行任务</p>";return;}
    box.innerHTML="";
    filtered.forEach(function(run){
      var row=document.createElement("div");
      row.className="runrow"+(run.id===currentRunId?" sel":"");
      var sc=run.phase==="completed"?"var(--green)":run.phase==="failed"?"var(--red)":"var(--cyan)";
      var name=run.task_name||run.run_label||"未命名";
      var time=(run.created_at||"").slice(11,19);
      row.innerHTML="<div class=runhead><span class=rid>#"+run.id+"</span><span style=color:"+sc+";font-size:11px>"+phaseCn(run.phase)+"</span><button type=button class=rdel data-del="+run.id+">✕</button></div><div class=rname title="+name+">"+name+"</div><div class=rmeta><span>"+run.current_round+"/"+run.max_rounds+" 轮</span><span>"+Math.round((run.tokens_consumed||0)/1000)+"K · "+time+"</span></div>";
      row.onclick=function(ev){if(ev&&ev.target&&ev.target.className==="rdel")return;selectRun(run.id);};
      var delBtn=row.querySelector("[data-del]");
      if(delBtn){delBtn.onclick=function(ev){ev.stopPropagation();delRun(run.id);};}
      box.appendChild(row);
    });
  }).catch(function(e){document.getElementById("runList").innerHTML="<p class=muted>加载失败："+e.message+"</p>";});
}

function delRun(rid){
  if(!confirm("确认删除 Run #"+rid+"？该操作不可恢复。"))return;
  fetch("/api/runs/"+rid,{method:"DELETE"}).then(function(r){return r.json();}).then(function(d){
    if(currentRunId===rid){currentRunId=null;document.getElementById("runDetail").style.display="none";}
    loadRuns();
  }).catch(function(e){alert("删除失败："+e.message);});
}

function selectRun(rid){
  currentRunId=rid;
  try{localStorage.setItem("loopforge_run",String(rid));}catch(e){}
  document.getElementById("runDetail").style.display="block";
  document.getElementById("detailTitle").innerHTML="<div class=flex style=gap:8px;flex-wrap:wrap><h2 style=color:var(--cyan);margin:0>Run #"+rid+"</h2><button type=button class=btn style=padding:5px 12px;font-size:12px onclick=rerun("+rid+")>↻ 重新跑</button><button type=button class=btn style=padding:5px 12px;font-size:12px onclick=editRerun("+rid+")>✎ 编辑重跑</button></div>";
  startPolling();
}

function rerun(rid){
  if(!confirm("用原配置重新运行 Run #"+rid+"？"))return;
  fetch("/api/runs/"+rid+"/config").then(function(r){return r.json();}).then(function(cfg){
    var payload={project_name:cfg.project_name,task_name:cfg.task_name,artifact_type:cfg.artifact_type,optimization_goal:cfg.optimization_goal,prompt_content:cfg.prompt_content,test_cases:cfg.test_cases||[],max_rounds:cfg.max_rounds||3,max_candidates_per_round:4,adapter_type:cfg.adapter_type||"llm_classifier",accuracy_weight:cfg.accuracy_weight,latency_weight:cfg.latency_weight,token_weight:cfg.token_weight,llm:cfg.llm||{},test_llm:cfg.test_llm||cfg.llm||{}};
    fetch("/api/optimization/run",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)}).then(function(r2){return r2.json();}).then(function(d){
      if(d.error){alert("重新跑失败："+d.error);return;}
      selectRun(d.run_id);loadRuns();
    });
  }).catch(function(e){alert("获取配置失败："+e.message);});
}

function editRerun(rid){
  fetch("/api/runs/"+rid+"/config").then(function(r){return r.json();}).then(function(cfg){
    document.getElementById("projectName").value=cfg.project_name||"";
    document.getElementById("taskName").value=cfg.task_name||"";
    document.getElementById("goal").value=cfg.optimization_goal||"";
    document.getElementById("prompt").value=cfg.prompt_content||"";
    var cs=(cfg.test_cases||[]).map(function(c){return c.question+" | "+c.expected_answer;});
    document.getElementById("cases").value=cs.join("\n");
    document.getElementById("maxRounds").value=cfg.max_rounds||3;
    if(cfg.accuracy_weight!=null&&cfg.accuracy_weight!==undefined){document.getElementById("wAccuracy").value=cfg.accuracy_weight;}
    if(cfg.latency_weight!=null&&cfg.latency_weight!==undefined){document.getElementById("wLatency").value=cfg.latency_weight;}
    if(cfg.token_weight!=null&&cfg.token_weight!==undefined){document.getElementById("wToken").value=cfg.token_weight;}
    if(cfg.llm){document.getElementById("apiKey").value=cfg.llm.api_key||"";document.getElementById("apiUrl").value=cfg.llm.api_base||"";document.getElementById("modelName").value=cfg.llm.model_name||"";}
    if(cfg.test_llm||cfg.llm){var _tl=cfg.test_llm||cfg.llm;document.getElementById("testApiKey").value=_tl.api_key||"";document.getElementById("testApiUrl").value=_tl.api_base||"";document.getElementById("testModelName").value=_tl.model_name||"";}
    if(typeof updateWeights==="function")updateWeights();
    setMsg("createMsg","<span style=color:var(--cyan)>已加载 Run #"+rid+" 的配置，修改后点击「创建并开始优化」</span>");
    go("create");
  }).catch(function(e){alert("获取配置失败："+e.message);});
}

var phaseOrder=["baseline","evaluating","reflecting","mutating","candidate_evaluation","pareto_selection","regression","reporting"];
function startPolling(){if(pollTimer)clearInterval(pollTimer);pollTimer=setInterval(pollStatus,2000);pollStatus();}
function pollStatus(){
  if(!currentRunId)return;
  fetch("/api/runs/"+currentRunId).then(function(r){return r.json();}).then(function(d){
    var phase=d.phase;
    document.getElementById("mRound").textContent=d.current_round;
    document.getElementById("mMaxRound").textContent=d.max_rounds;
    document.getElementById("mStatus").textContent=phaseCn(phase);
    var idx=phaseOrder.indexOf(phase);
    document.querySelectorAll("#stageFlow .stage").forEach(function(s){s.classList.remove("done","active");var si=phaseOrder.indexOf(s.getAttribute("data-s"));if(si<idx||phase==="completed")s.classList.add("done");else if(si===idx)s.classList.add("active");});
    var pct=phase==="completed"?100:phase==="failed"?0:Math.round(((idx+1)/phaseOrder.length)*100);
    document.getElementById("pct").textContent=pct+"%";
    document.getElementById("progressBar").style.width=pct+"%";
    pollLogs();
    if(phase==="completed"){clearInterval(pollTimer);loadCandidates();loadReport();loadRuns();}
    else if(phase==="failed"){clearInterval(pollTimer);loadRuns();}
  }).catch(function(e){});
}

function pollLogs(){
  if(!currentRunId)return;
  fetch("/api/runs/"+currentRunId+"/logs").then(function(r){return r.json();}).then(function(logs){
    var box=document.getElementById("console");
    if(!logs||logs.length===0){box.innerHTML="<span class=muted>暂无日志</span>";return;}
    var html="";
    for(var i=0;i<logs.length;i++){var l=logs[i];var t=l.created_at?l.created_at.slice(11,19):"";html+="<div><span style=color:var(--muted)>["+t+"]</span> "+l.message+"</div>";}
    box.innerHTML=html;box.scrollTop=box.scrollHeight;
  });
}

function esc(s){if(!s)return "";return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/\n/g,"<br>");}

function strategyCn(s){if(s==="local_repair")return "局部修复";if(s==="global_rewrite")return "整体重写";if(s==="mock")return "模拟";return s||"";}
function phaseCn(p){var m={created:"已创建",validating:"校验中",baseline:"基线执行",evaluating:"评估中",failure_analysis:"失败分析",reflecting:"反思中",mutating:"候选生成",candidate_evaluation:"候选评估",pareto_selection:"Pareto筛选",regression:"回归验证",reporting:"报告生成",paused:"已暂停",completed:"已完成",failed:"失败"};return m[p]||p;}

function loadCandidates(){
  if(!currentRunId)return;
  fetch("/api/runs/"+currentRunId+"/candidates").then(function(r){return r.json();}).then(function(list){
    var box=document.getElementById("candidateList");
    if(!list||list.length===0){box.innerHTML="<p class=muted>暂无候选</p>";return;}
    box.innerHTML="";
    list.sort(function(a,b){return (b.composite_score||0)-(a.composite_score||0);});
    list.forEach(function(c){
      var div=document.createElement("div");div.className="candidate"+(c.is_pareto_optimal?" selected":"");div.style.marginBottom="8px";div.style.padding="12px 16px";
      var sc=c.composite_score?Math.round(c.composite_score*1000)/1000:0;
      var content=esc(c.content);
      var cid="cand_"+c.id;
      var vlabel=c.version_label?("<span style=color:var(--cyan)>"+c.version_label+"</span>"):"<span style=color:var(--muted)>无版本号</span>";
      var lat="";
      if(c.latency_avg_ms!=null){lat='<div style="font-size:12px;color:var(--muted);margin-bottom:8px">耗时 平均 '+c.latency_avg_ms+'s / 最长 '+c.latency_max_ms+'s / 最短 '+c.latency_min_ms+'s / '+c.execution_count+' 条用例</div>';}
      div.innerHTML="<div class=head style=margin-bottom:8px><span class=pill "+(c.is_pareto_optimal?"done":"obs")+">"+(c.is_pareto_optimal?"★ Pareto":"候选")+"</span><span class=tag>"+strategyCn(c.mutation_strategy)+"</span><span class=tag>第"+c.round_number+"轮</span><span class=tag>包编号 "+vlabel+"</span><b style=color:var(--cyan)>综合分 "+sc+"</b><button type=button class=btn style=padding:3px 10px;font-size:12px onclick=togglePrompt('"+cid+"')>查看 Prompt</button></div>"+lat+"<div id="+cid+" style=display:none;background:var(--panel2);padding:12px;border-radius:8px;font-size:13px;max-height:300px;overflow-y:auto>"+content+"</div>";
      box.appendChild(div);
    });
  });
}

function togglePrompt(id){
  var el=document.getElementById(id);
  if(!el)return;
  el.style.display=el.style.display==="none"?"block":"none";
}

function loadReport(){
  if(!currentRunId)return;
  fetch("/api/runs/"+currentRunId+"/report").then(function(r){return r.json();}).then(function(d){
    if(d.detail){document.getElementById("reportCard").innerHTML="<p class=muted>报告尚未生成</p>";return;}
    var content=esc(d.recommended_content);
    var html="<div class=head><h3>推荐结果</h3><span class=pill done>✓ 已完成</span></div>";
    html+="<p>推荐候选：<b>#"+d.recommended_candidate_id+"</b>（"+(d.recommended_version_label||"")+"）</p>";
    if(d.summary){html+="<p class=muted>摘要："+d.summary+"</p>";}
    if(d.recommended_content){html+="<div style=margin:10px 0;font-weight:600>推荐的优化后 Prompt：</div><div style=background:var(--panel2);padding:14px;border-radius:8px;font-size:13px;max-height:400px;overflow-y:auto>"+content+"</div>";}
    document.getElementById("reportCard").innerHTML=html;
  }).catch(function(){document.getElementById("reportCard").innerHTML="<p class=muted>报告加载失败</p>";});
}

(function(){
  var saved=null;
  try{saved=localStorage.getItem("loopforge_run");}catch(e){}
  if(saved&&!isNaN(parseInt(saved))){currentRunId=parseInt(saved);go("monitor");}
})();