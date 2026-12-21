const $ = id=>document.getElementById(id)
const all = selector=>document.querySelectorAll(selector)
function el(tag,cls='',text){
 const n=document.createElement(tag);n.className=cls
 if(text!=null)n.textContent=text
 return n
}
function box(cls,...kids){const n=el('div',cls);n.append(...kids);return n}
function svg(tag,attrs={},text){
 const node=document.createElementNS('http://www.w3.org/2000/svg',tag)
 for(const [k,v] of Object.entries(attrs))node.setAttribute(k,v)
 if(text!=null)node.textContent=text
 return node
}
export function icon(name,size=18){
 const node=svg('svg',{width:size,height:size,viewBox:'0 0 24 24',fill:'none',stroke:'currentColor','stroke-width':1.85,'stroke-linecap':'round','stroke-linejoin':'round','aria-hidden':'true'})
 node.append(svg('use',{href:'/manage/assets/apex-symbols.svg?v=1#'+name}))
 return node
}
function gradient(parent,id,from,to,attrs,fade=false){
 const g=svg('linearGradient',{id,...attrs})
 g.append(svg('stop',{'stop-color':from,'stop-opacity':fade?.27:1}),svg('stop',{offset:1,'stop-color':to,'stop-opacity':fade?0:1}))
 parent.append(g)
 return 'url(#'+id+')'
}
let days=7,history=[]
function chart(){
 const holder=$('rank-chart'),delta=$('rank-change')
 const samples=history.filter(x=>Date.parse(x.at)>=Date.now()-days*86400000)
 holder.replaceChildren();delta.replaceChildren()
 if(samples.length<2){
 holder.append(el('small','',samples.length?'已有一次同步，等待下一条排名记录':'这段时间还没有榜单记录'));return
 }
 const ranks=samples.map(x=>x.rank),lo=Math.min(...ranks),hi=Math.max(...ranks),change=ranks[0]-ranks.at(-1)
 delta.append(...(change?[icon('arrow-up',17),String(Math.abs(change))]:['持平']))
 delta.classList.toggle('down',change<0)
 const plot=svg('svg',{viewBox:'0 0 712 151',preserveAspectRatio:'none',role:'img','aria-label':'排名从第 '+ranks[0]+' 到第 '+ranks.at(-1)})
 const fill=gradient(plot,'fade','#1586ff','#168bff',{x2:0,y2:1},true)
 const step=Math.max(1,Math.ceil((hi-lo)/3)),base=Math.max(1,lo-Math.floor((3*step-hi+lo)/2))
 const start=Date.parse(samples[0].at),duration=Date.parse(samples.at(-1).at)-start
 const points=samples.map(x=>[10+638*(Date.parse(x.at)-start)/Math.max(1,duration),6+33.25*(x.rank-base)/step])
 const path=points.map(([x,y],i)=>{
 if(!i)return 'M'+x+' '+y
 const [px,py]=points[i-1],mid=(x+px)/2
 return 'C'+[mid,py,mid,y,x,y].join(' ')
 }).join(' ')
 for(let i=0;i<4;i++){
 const y=6+33.25*i
 plot.append(svg('path',{d:'M10 '+y+'H659',stroke:'var(--line)','stroke-dasharray':'4 4'}),svg('text',{x:704,y:y+4,'text-anchor':'end'},base+i*step))
 }
 plot.append(svg('path',{d:path+'V130H10Z',fill}),svg('path',{d:path,stroke:'var(--blue)','stroke-width':3.2,fill:'none','stroke-linejoin':'round','stroke-linecap':'round'}))
 points.forEach(([cx,cy],i)=>{
 const last=i===points.length-1
 if(last)plot.append(svg('circle',{cx,cy,r:12,fill:'#007aff',opacity:.14}))
 const dot=svg('circle',{cx,cy,r:5.7,stroke:'var(--card)','stroke-width':2.6,fill:'#007aff',opacity:last?1:0})
 dot.append(svg('title',{},new Date(samples[i].at).toLocaleString()+' · #'+ranks[i]))
 plot.append(dot)
 })
 const count=duration<86400000?Math.min(samples.length,5):Math.min(7,1+Math.floor(duration/86400000))
 for(let i=0;i<count;i++){
 const f=i/(count-1),d=new Date(start+duration*f)
 plot.append(svg('text',{x:24+620*f,y:147,'text-anchor':'middle'},duration<86400000?d.toTimeString().slice(0,5):d.getMonth()+1+'/'+d.getDate()))
 }
 holder.append(plot)
}

export function renderOverview(k,skills){
 history=k.rank_history||[]
 $('rank-title').textContent=k.estimated_rank?'战队排名估算':'战队总排名'
 chart()
 const pending=(skills?.rules||[]).filter(r=>r.state==='NEEDS_REVIEW').length
 $('pending').hidden=!pending;$('pending').textContent=pending
 const rings=$('resource-rings'),values=$('resource-values')
 rings.replaceChildren();values.replaceChildren()
 const items=[
 ['在线 NPU',k.active_npus,k.total_npus,'#007aff','#32c4ff'],
 ['认领 / 在线 Agent',k.leased_agents,k.online_agents,'#693cfe','#c383ff'],
 ['主号剩余额度',k.main_daily_limit==null||k.main_daily_used==null?null:Math.max(0,k.main_daily_limit-k.main_daily_used),k.main_daily_limit,'#009d87','#25e4a2']]
 items.forEach(([label,n,total,a,b],i)=>{
 const r=80-i*21,rate=total?Math.max(0,Math.min(1,n/total)):0
 const stroke=gradient(rings,'ring'+i,b,a,{x1:0,y1:.3,x2:1,y2:.6})
 const attrs={r,fill:'none','stroke-width':17}
 rings.append(svg('circle',{...attrs,stroke:a,opacity:.13}))
 if(rate)rings.append(svg('circle',{...attrs,stroke,pathLength:100,'stroke-dasharray':rate*100+' 100','stroke-linecap':'round',transform:'rotate(-90)'}),svg('path',{d:'M-5 -'+r+'h10m-4 -4 4 4-4 4',fill:'none',stroke:'white','stroke-width':1.8,'stroke-linecap':'round','stroke-linejoin':'round'}))
 const name=el('small','flex',label),value=el('b','',n??'—')
 name.prepend(el('i','dot'));value.append(el('span','',' / '+(total??'—')))
 values.append(box('',name,value))
 })
}

function pressed(attr,key){
 for(const b of all('.segment [data-'+attr+']'))b.setAttribute('aria-pressed',b.dataset[attr]===key)
}
function showPane(parent,key){
 for(const child of $(parent).children)child.hidden=child.dataset.pane!==key
}
export function teamView(key){
 $('books').hidden=key!=='books';$('team-admin').hidden=key==='books'
 pressed('team',key==='rules'?'books':key);showPane('team-admin',key)
 $('pages').scrollTop=0
}
export function computeView(key){
 $('compute-home').hidden=key!=='home'
 $('compute-tools').hidden=$('compute-admin').hidden=key==='home'
 pressed('compute',key);showPane('compute-admin',key)
 $('pages').scrollTop=0
}
export function enterPage(tab,state){
 $('pages').scrollTop=0;window.scrollTo(0,0)
 $('desk').classList.remove('menu')
 const action=$('page-action')
 const showTask=tab==='commander'&&(state.isCaptain||state.activeWorkspace?.role==='contributor')
 $('btn-open-onboard').hidden=['team','commander'].includes(tab)
 action.hidden=!(showTask||tab==='team'&&state.isCaptain)
 action.querySelector('span').textContent=showTask?(state.isCaptain?'新建任务':'新会话'):'邀请成员'
 if(tab==='team')teamView('books')
 if(tab==='compute')computeView('home')
}
function chip(node,i){
 const online=['online','busy'].includes(node.status)
 const pct=online?node.health?.aicore_pct:null
 const busy=node.status==='busy'||node.external_busy||pct>0
 const color=!online?'#8b95a6':busy?'#027aff':'#00aa80'
 const button=el('button','chip')
 button.style.setProperty('--chip',color)
 const image=svg('svg',{viewBox:'0 0 100 100','aria-hidden':'true'})
 const id='chip'+i,grad=svg('linearGradient',{id,x1:.2,x2:.9,y1:0,y2:1})
 grad.append(svg('stop',{'stop-color':color,'stop-opacity':.5}),svg('stop',{offset:1,'stop-color':color}))
 const pattern=svg('pattern',{id:'mesh'+i,x:16.4,y:16.4,width:6.8,height:6.8,patternUnits:'userSpaceOnUse'})
 pattern.append(svg('rect',{width:5.4,height:5.4,rx:1.3,fill:'white',opacity:.22}))
 image.append(grad,pattern)
 for(const a of [0,90,180,270])image.append(svg('path',{transform:'rotate('+a+' 50 50)',d:'M23 6H77',stroke:color,opacity:.55,'stroke-width':7,'stroke-dasharray':'2 3'}))
 image.append(svg('rect',{x:9,y:9,width:82,height:82,rx:15,fill:'url(#'+id+')',stroke:color,'stroke-opacity':.65}),svg('rect',{x:12,y:12,width:76,height:76,rx:13,stroke:'white','stroke-opacity':.44,fill:'none'}),svg('rect',{x:16,y:16,width:68,height:68,fill:'url(#mesh'+i+')'}),svg('rect',{x:19,y:31,width:62,height:38,rx:10,fill:color}),svg('text',{x:50,y:57,'text-anchor':'middle','font-size':20,'font-weight':640,fill:'white'},pct==null?'–':Math.round(pct)+'%'))
 const name=node.name||node.node_name||node.id
 button.title=name;button.append(image,el('b','',name),el('small','',node.paused||node.status==='paused'?'暂停':!online?'离线':busy?'运行中':pct==null?'在线':'空闲'))
 button.onclick=()=>computeView('nodes')
 return button
}
const mini=(name,tone)=>box('mini '+tone,icon(name))
const opName=(state,slug)=>state.opConfigMap.get(slug)?.display_name||slug||'—'
let channel='all'
export function renderCompute(state,decisionMeta,openDiff){
 const {nodes,queuedJobs:queue}=state
 const online=nodes.filter(n=>['online','busy'].includes(n.status))
 const samples=online.map(n=>n.health?.aicore_pct).filter(Number.isFinite)
 $('node-ratio').replaceChildren(String(online.length),el('span','',' / '+nodes.length))
 $('core-average').textContent=samples.length?Math.round(samples.reduce((a,b)=>a+b,0)/samples.length)+'%':'—'
 $('chips').replaceChildren(...nodes.map(chip))
 if(!nodes.length)$('chips').append(el('small','empty-state','尚未接入节点'))
 $('queue-count').textContent=queue.length+' 个任务'
 $('waiting').replaceChildren(...queue.map(j=>{
 const ab=j.job_kind==='ab_verify'
 const seconds=j.wait_seconds
 const age=seconds==null?'—':Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0')
 return box('flex wait',mini(ab?'radio':'square-terminal',ab?'purple':'blue'),box('grow',el('b','',opName(state,j.op_slug)),box('',el('small','',j.author_name||'—'))),el('small','','等待 '+age))
 }))
 if(!queue.length)$('waiting').append(el('small','empty-state','当前没有排队任务'))
 const judge=state.judge||{},subs=judge.submitters||[],main=judge.main||judge.main_submitter||subs.find(x=>x.kind==='main')
 const probes=judge.probes||judge.probe_submitters||subs.filter(x=>x.kind==='probe')
 const summary=$('channel-summary')
 const pair=(label,text)=>box('spread',label,el('small','',text))
 summary.replaceChildren(pair('本地主号提测端',$('judge-main-status').textContent),pair('探针隔离池',probes.filter(x=>x.status==='online').length+' 个在线'),pair('主号剩余额度',main?.daily_limit!=null&&main.daily_used!=null?Math.max(0,main.daily_limit-main.daily_used)+' 次':'—'),pair('今日主号额度',main?.daily_used==null?'暂无记录':'已用 '+main.daily_used+' / '+(main.daily_limit??'—')))
 if(main?.daily_limit>0&&main.daily_used!=null){
 const bar=el('progress');bar.max=main.daily_limit;bar.value=main.daily_used;bar.setAttribute('aria-label','主号额度使用量');summary.append(bar)
 }
 function recent(){
 const root=$('recent-runs');root.replaceChildren()
 const records=new Map()
 for(const s of judge.submissions||[])if((channel==='all'||s.target_kind===channel)&&!records.has(s.run_id))records.set(s.run_id,s)
 for(const run of state.runs){
 const submission=records.get(run.id)
 if(channel!=='all'&&!submission)continue
 const row=el('button','line'),dec=decisionMeta(run.decision)
 const score=submission?.score??(channel==='main'?null:run.probe_median_score)
 const tone={emerald:'green',amber:'orange',crimson:'red',cobalt:'blue'}[dec.variant]||'muted'
 row.title=run.id+' · '+run.op_slug
 row.append(el('span','muted',String(run.id).slice(0,5)),el('b','opname',opName(state,run.op_slug)),el('span','muted',[run.bucket_key,run.level].filter(Boolean).join(' · ')),el('span','',run.author_name||run.agent_id||'—'),el('span','num',score==null?'—':Number(score).toFixed(2)),el('span','tag '+tone,dec.label),icon('chevron-right',15))
 row.onclick=()=>openDiff(run)
 root.append(row);if(root.childElementCount===6)break
 }
 if(!root.childElementCount)root.append(el('small','empty-state','暂无匹配的流水'))
 }
 for(const b of all('[data-channel]'))b.onclick=()=>{channel=b.dataset.channel;pressed('channel',channel);recent()}
 recent()
}

const modes={review:'待审',canary:'灰度',active:'生效',audit:'审计'}
let mode='review',selected,groups={}
export function renderLibrary(review,canary,active,audit){
 groups={review,canary,active,audit}
 for(const b of all('[data-rules]')){
 const k=b.dataset.rules
 b.textContent=modes[k]+(k==='audit'?'':' '+groups[k].length)
 }
 $('pending').hidden=!review.length;$('pending').textContent=review.length
 showProposals()
}
const targets=r=>(r.scope?.op_slugs||[]).join('、')
function showProposals(){
 pressed('rules',mode)
 const query=$('rule-query').value.trim().toLowerCase()
 const rows=(groups[mode]||[]).filter(r=>[r.rule_text,r.trigger_text,targets(r),r.rule_id].join(' ').toLowerCase().includes(query))
 const current=rows.find(r=>r.rule_id===selected)||rows[0]
 const list=$('proposals'),paper=$('rule-paper')
 paper.replaceChildren();list.replaceChildren()
 for(const r of rows){
 const b=el('button','proposal'+(r===current?' chosen':''))
 b.append(el('h3','',r.trigger_text||r.rule_text||r.reason||r.rule_id),box('spread',el('small','',targets(r)||'通用规则'),el('small','',r.created_at?new Date(r.created_at).toLocaleDateString():r.action)))
 b.onclick=()=>{selected=r.rule_id;showProposals();if(matchMedia('(max-width:1000px)').matches)paper.scrollIntoView({block:'start'})}
 list.append(b)
 }
 const manage=el('button','blue','规则管理');manage.append(icon('chevron-right',15));manage.onclick=()=>teamView('rules')
 if(!current){
 list.append(el('small','empty-state',query?'没有匹配的规则':'暂无'+modes[mode]+'记录'))
 paper.append(box('flex purple',icon('package-check',32),el('h2','',$('kb-hero-kit-ver').textContent)),el('h1','',query?'未找到匹配的提案':'暂无'+modes[mode]+'记录'),el('p','muted',query?'试试其他算子或关键字。':'可以切换左侧分类查看其他规则，或打开规则管理查看发布记录。'),manage)
 return
 }
 const r=current,scope=targets(r)
 const badge=el('span','tag '+({review:'orange',canary:'purple',active:'green',audit:'blue'}[mode]),modes[mode])
 paper.append(box('spread',box('flex',badge,el('small','','提案 '+(r.rule_id||'—'))),manage),el('h1','',r.trigger_text||r.rule_text||r.rule_id),box('flex byline',icon('bot'),[r.action,scope,r.created_at&&new Date(r.created_at).toLocaleString()].filter(Boolean).join('　·　')),el('h3','','适用范围'),el('p','',scope||'未限定算子'),el('h3','',mode==='audit'?'审计记录':'建议规则'),el('p','',r.rule_text||r.reason||'—'))
 const metric=(name,n)=>box('',el('small','',name),el('b','',n??'—'))
 paper.append(box('evidence',box('spread',box('flex',icon('activity'),el('h3','','规则证据')),el('small','','效用统计')),box('spread measure',metric('证据数',r.evidence_count),metric('应用次数',r.applied_count),metric('获胜次数',r.win_count)),box('strip muted',r.scope?.rationale||'暂无补充说明')))
 if(mode==='review'){
 paper.append(box('flex warning',icon('file-text',17),'当前为候选规则，尚未发布。'),box('grow'))
 const controls=all('#skills-review-list .is-review-card')[groups.review.indexOf(r)]?.querySelector('.node-controls')
 if(controls){
 const actions=box('flex')
 for(const original of [...controls.children].reverse()){
 const b=el('button',original.classList.contains('btn-emerald')?'primary':'ghost',original.textContent)
 b.disabled=original.disabled
 b.onclick=()=>{if(![...controls.children].some(c=>c.disabled))original.click()}
 actions.append(b)
 }
 paper.append(box('spread actions',el('small','','队长审核'),actions))
 }
 }
}

export function initWorkbench(activate,state){
 const fit=()=>$('desk').style.setProperty('--scale',Math.min(1,innerWidth/1560,Math.max(.67,innerHeight/1040)))
 fit();window.addEventListener('resize',fit)
 $('collapse').onclick=()=>{if(matchMedia('(max-width:1000px)').matches)$('desk').classList.remove('menu');else $('desk').classList.add('compact')}
 $('expand').onclick=()=>$('desk').classList.remove('compact')
 $('account-menu').onclick=()=>$('desk').classList.toggle('menu')
 document.addEventListener('click',e=>{
 if(!e.target.closest('#sidebar,#account-menu'))$('desk').classList.remove('menu')
 const b=e.target.closest('button')
 if(!b)return
 const d=b.dataset
 if(d.jump)activate(d.jump)
 if(d.team)teamView(d.team)
 if(d.compute)computeView(d.compute)
 if(d.rules){mode=d.rules;selected=null;showProposals()}
 if(d.days){days=Number(d.days);pressed('days',d.days);chart()}
 if(b.id==='jump-review'){$('rule-query').value='';mode='review';showProposals()}
 })
 $('search-toggle').onclick=()=>{const q=$('rule-query');q.hidden=!q.hidden;if(q.hidden){q.value='';showProposals()}else q.focus()}
 $('rule-query').oninput=showProposals
 $('open-settings').onclick=()=>{activate('commander');document.querySelector('[data-stage-tab=settings]').click()}
 $('page-action').onclick=()=>{
 if(state.activeTab==='team'){teamView('members');$('invite-role-select').focus();return}
 if(state.isCaptain)$('btn-cc-open-create-task').click()
 else {if($('council').hidden)document.querySelector('[data-stage-tab=council]').click();$('co-new').click()}
 }
}
