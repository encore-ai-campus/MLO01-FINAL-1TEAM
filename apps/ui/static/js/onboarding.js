const root = document.querySelector("#onboarding");
const $ = selector => root.querySelector(selector);
const roles = {admin:"시스템 관리자", company_admin:"전사 관리자", employee:"일반 직원", new_hire:"신입사원", dept_manager:"부서장"};
const states = {
  registered:"등록 완료", provisioning:"계정 생성 중", scheduled:"입사 예정", pending_setup:"최초 설정 대기",
  active:"사용 가능", failed:"처리 실패", review_required:"확인 필요", inactive:"비활성", locked:"잠김", pending:"최초 설정 대기"
};
const adResults = {queued:"대기", accepted:"처리 중", created:"생성 완료", failed:"실패"};
const errors = {
  400:"입력한 사번, 영문 성명과 입사일을 확인해 주세요.",
  401:"인증을 확인할 수 없습니다. 본인 비밀번호와 로그인 상태를 확인해 주세요.",
  403:"접근 권한이 없습니다. 담당 부서에 문의해 주세요.",
  404:"현재 이 업무를 사용할 수 없습니다. 담당자에게 문의해 주세요.",
  409:"중복 등록, 재입사 또는 조직 변경 여부를 확인해 주세요. 이미 등록된 경우 처리 현황에서 확인하세요.",
  422:"입력 항목의 형식을 확인해 주세요.",
  429:"요청이 많습니다. 잠시 후 다시 시도해 주세요."
};
const lookup = (map, key, fallback="확인 필요") => Object.hasOwn(map,key) ? map[key] : fallback;
const str = value => typeof value === "string" && value.trim() ? value : "—";
const isId = value => typeof value === "string" && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(value);
const time = value => typeof value === "string" && Number.isFinite(Date.parse(value))
  ? new Date(value).toLocaleString("ko-KR",{timeZone:"Asia/Seoul",hour12:false}) : "—";
function el(tag, value, cls) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (cls) item.className = cls;
  return item;
}
function button(label, run, cls) {
  const item = el("button", label, cls);
  item.type = "button";
  item.onclick = run;
  return item;
}
function badge(status) {
  const label = lookup(states,status);
  const tone = status==="active" ? "good" : status==="inactive" ? "off" :
    ["확인 필요","잠김","처리 실패"].includes(label) ? "warn" : "";
  return el("span",label,"ob-badge "+tone);
}
function details(items, dl=el("dl")) {
  dl.replaceChildren();
  for (const [key,value] of items) dl.append(el("dt",key),el("dd",str(value)));
  return dl;
}
function table(labels,rows,empty) {
  if (!rows.length) return el("p",empty,"ob-empty");
  const t = el("table"), head = t.createTHead().insertRow();
  for (const title of labels) head.append(el("th",title));
  const body = t.createTBody();
  for (const cells of rows) {
    const tr = body.insertRow();
    for (const cell of cells) tr.insertCell().append(cell instanceof Node ? cell : str(cell));
  }
  return t;
}
function check(ok) {
  if (!ok) throw new Error("응답을 확인할 수 없습니다. 처리 현황을 다시 조회해 주세요.");
}
function message(e) {
  return e.name==="TypeError" || e.name==="TimeoutError" || e.name==="AbortError"
    ? "연결이 끊겼습니다. 처리 현황을 먼저 확인해 주세요." : e.message;
}

export function start() {
  const stage = $("#ob-stage"), notice = $("#ob-notice"), dialog = $("#ob-dialog");
  const secret = $("#operation-password"), send = $("#ob-send"), back = $("#ob-back");
  const actor = root.dataset.actor, base = root.dataset.api;
  const labels = {new:"신규 입사자 등록", status:"입사자 등록 및 처리 현황", hr:"인사정보 관리",
    inbox:"알림함", systems:"계정 관리", jobs:"계정 생성 현황"};
  let ctx, current, controller, busy=false, gone=false, operation, tabs=[], draftKey, draftSignature;
  const system = actor==="admin";
  const hr = () => actor==="dept_manager" && ctx.can_hr===true;
  const unit = row => {
    const label=row.dept_name || (row.dept_code===ctx.dept_code ? ctx.dept_name : null) ||
      (Object.hasOwn(ctx.departments || {},row.dept_code) ? ctx.departments[row.dept_code] : null);
    return label && label!==row.dept_code ? label : "부서명 확인 필요";
  };
  const mode = value => lookup({local:"LOCAL",ad:"AD"},String(value).toLowerCase());
  const show = (value="",error=false) => {
    notice.classList.toggle("error",error);
    notice.textContent=value;
  };
  async function api(path,body,status=200) {
    const signal = controller.signal;
    const response = await fetch(base+"/"+path,{
      credentials:"same-origin",mode:"same-origin",cache:"no-store",redirect:"error",
      method:body===undefined ? "GET":"POST",signal:AbortSignal.any([signal,AbortSignal.timeout(20000)]),
      headers:body===undefined ? {Accept:"application/json"} : {"Content-Type":"application/json",Accept:"application/json"},
      body:body===undefined ? undefined : JSON.stringify(body)
    });
    const data = await response.json().catch(()=>null);
    if (signal.aborted || gone) throw new DOMException("중단","AbortError");
    if (response.status!==status) {
      const code=data?.error?.code;
      const reason=lookup({
        MANAGER_REVIEW_REQUIRED:"상급자를 확정하지 못했습니다. 인사팀에 조직정보 확인을 요청해 주세요.",
        ORGANIZATION_CHANGED:"조직정보가 변경되었습니다. 새로고침 후 다시 확인해 주세요.",
        REHIRE_REVIEW_REQUIRED:"재입사 여부는 인사팀의 동일인 확인이 필요합니다."
      },code,lookup(errors,response.status,"서버 응답을 확인할 수 없습니다. 다시 등록하기 전에 처리 현황을 확인하세요."));
      throw new Error(reason);
    }
    check(data && typeof data==="object" && !data.error);
    return data;
  }
  function close() {
    secret.value="";
    operation=null;
    $("#ob-details").replaceChildren();
    $("#ob-alert").textContent="";
    dialog.close();
  }
  function confirm(title,items,action,run) {
    show();
    $("#ob-dialog-title").textContent=title;
    details(items,$("#ob-details"));
    secret.disabled=send.hidden=$("#ob-secret-label").hidden=!run;
    back.textContent=run ? "돌아가기":"닫기";
    send.textContent=action || "";
    operation=run;
    dialog.showModal();
    (run ? secret:back).focus();
  }
  back.onclick=close;
  dialog.oncancel=e=>{e.preventDefault();if(!busy)close();};
  $("#ob-confirm").onsubmit=async event=>{
    event.preventDefault();
    if (!operation || busy) return;
    if (!secret.value.trim()) {$("#ob-alert").textContent="본인 비밀번호를 입력해 주세요.";return;}
    busy=true;
    send.disabled=back.disabled=$("#ob-refresh").disabled=true;
    $("#ob-alert").textContent="처리하고 있습니다.";
    try {
      const pending=operation(secret.value);
      secret.value="";
      await pending;
      close();
    } catch(e) {
      if(!gone) {
        $("#ob-alert").textContent=message(e);
        secret.focus();
      }
    } finally {
      busy=false;
      send.disabled=back.disabled=$("#ob-refresh").disabled=false;
    }
  };
  function box(title) {
    const section=el("section",undefined,"ob-box");
    section.append(el("h2",title));
    stage.append(section);
    return section;
  }
  function showForm() {
    const form=$("#ob-new").content.firstElementChild.cloneNode(true);
    stage.append(form);
    const org=[["회사",ctx.company_name],["주 소속 부서",unit(ctx)],["상급자",ctx.manager_name]];
    details(org,$("#ob-organization"));
    details([["인증 방식",mode(ctx.auth_mode)],["로그인 ID","최종 확인 단계에서 미리보기"]],$("#ob-account"));
    if (!ctx.organization_version || !ctx.manager_id || org.some(([,v])=>str(v)==="—")) {
      form.querySelector("button").disabled=true;
      show("현재 조직 또는 상급자를 확인할 수 없습니다. 인사팀에 문의해 주세요.",true);
      return;
    }
    const submit=form.querySelector("button");
    form.onsubmit=async e=>{
      e.preventDefault();
      if (busy || submit.disabled) return;
      const values={};
      for (const key of ["name","last_name","first_name","employee_no","position","job_title","hire_date","role","email"]) {
        const input=form.elements.namedItem(key), value=input.value.trim();
        if (!value && input.required) {show("필수 항목을 입력해 주세요.",true);input.focus();return;}
        if (value) values[key]=value;
      }
      if(!["employee","new_hire"].includes(values.role))return;
      const snap=JSON.stringify(values);
      if (!/^[가-힣]{2,40}$/.test(values.name)) {show("한글 성명을 2~40자로 입력하세요.",true);form.elements.namedItem("name").focus();return;}
      if (!/^[a-zA-Z0-9_-]{1,32}$/.test(values.employee_no)){show("사번은 영문·숫자·밑줄·붙임표를 사용해 32자 이내로 입력하세요.",true);form.elements.employee_no.focus();return;}
      submit.disabled=true;
      show("로그인 ID를 확인하고 있습니다.");
      try {
        const result=await api("hires/preview",{last_name:values.last_name,first_name:values.first_name});
        if(!form.isConnected)return;
        if (Object.entries({...values,email:values.email||""}).some(([k,v])=>form.elements.namedItem(k).value.trim()!==v)){
          show("입력 정보가 바뀌었습니다. 다시 확인해 주세요.",true);
          return;
        }
        check(result.status==="preview" && str(result.login_id)!=="—");
        if (draftSignature!==snap) {draftKey=crypto.randomUUID();draftSignature=snap;}
        const review=[["성명",values.name],["영문 성명",values.last_name+" "+values.first_name],["사번",values.employee_no],
          ...org,["직급",values.position],["직책",values.job_title],["구분",lookup(roles,values.role)],["입사일",values.hire_date],
          ["이메일",values.email],["인증 방식",mode(ctx.auth_mode)],["예상 로그인 ID",result.login_id],["안내","등록 시 중복 여부에 따라 ID가 달라질 수 있습니다."]];
        show();
        confirm("등록 전 최종 확인",review,"등록 확정",async password=>{
          const saved=await api("hires",{...values,request_id:draftKey,organization_version:ctx.organization_version,password},201);
          check(isId(saved.id) && str(saved.login_id)!=="—" && str(saved.activation_date)!=="—" && Object.hasOwn(states,saved.status));
          draftKey=draftSignature=null;
          form.reset();
          stage.replaceChildren();
          show("입사자 정보가 등록되었습니다.");
          const done=box("등록 완료");
          done.append(details([["성명",values.name],["로그인 ID",saved.login_id],["소속",unit(ctx)],["상급자",ctx.manager_name],
            ["활성화 기준일",saved.activation_date],["계정 상태",states[saved.status]]]),
            el("p",saved.status==="failed" ? "계정 생성에 실패했습니다. 다시 등록하지 말고 IT팀에 문의해 주세요." :
              "계정 활성화 및 최초 설정 여부는 처리 현황에서 확인하세요."),
            button("처리 현황 보기",()=>navigate("status"),"ob-primary"),button("다른 입사자 등록",()=>navigate("new")));
        });
      } catch(err) {if(form.isConnected)show(message(err),true);}
      finally {submit.disabled=false;}
    };
  }
  async function hrRecord(person, facts) {
    if (!hr() || current!=="hr")return;
    const path="hires/"+person.id+"/hr";
    const report=box("인사정보 상세");
    report.id="ob-record";
    report.tabIndex=-1;
    report.append(details(facts));
    report.focus();
    try {
      const meta=await api(path);
      if(!report.isConnected)return;
      check(Number.isInteger(meta.version) && Array.isArray(meta.actions) && Array.isArray(meta.history));
      const operations={correct:"직급·직책 정정",transfer:"주 부서 이동",retire:"퇴직 처리",rehire_review:"재입사 동일인 확인 요청"};
      const allowed=Object.keys(operations).filter(op=>meta.actions.includes(op));
      const form=el("form"), select=el("select");
      const fields=el("div",undefined,"ob-fields"), help=el("p");
      const submit=el("button","변경 정보 확인","ob-primary");
      function field(key,title,value,control=el("input")) {
        control.name=key;
        control.required=true;
        control.value=value || "";
        const label=el("label",title);
        label.append(control);
        fields.append(label);
      }
      if(allowed.length){
        select.setAttribute("aria-label","인사 변경 유형");
        for(const op of allowed)select.add(new Option(operations[op],op));
        function change(){
          fields.replaceChildren();
          submit.disabled=false;
          const op=select.value;
          if(op==="correct"){
            field("position","직급",person.position);
            field("job_title","직책",person.job_title);
          } else if(op==="transfer"){
            const target=el("select");
            target.add(new Option("부서 선택",""));
            for (const dept of meta.departments || []) {
              if(dept.dept_code && dept.dept_name && dept.dept_code!==person.dept_code)
                target.add(new Option(dept.dept_name,dept.dept_code));
            }
            field("dept_code","이동할 주 부서","",target);
            submit.disabled=target.options.length<2;
          }
          help.textContent=lookup({correct:"인사 원본의 직급과 직책을 정정합니다.",transfer:"주 부서가 변경되고 사용 중인 세션이 종료됩니다.",
            retire:"퇴직을 반영하고 접속을 차단합니다. 사용 중인 세션이 종료됩니다.",rehire_review:"동일인 확인을 요청합니다. 계정은 활성화되지 않습니다."},op);
        }
        select.onchange=change;
        form.append(select,fields,help,submit);
        report.append(form);
        change();
        let last,key;
        form.onsubmit=e=>{
          e.preventDefault();
          const action=select.value;
          if(!allowed.includes(action) || busy || !report.isConnected)return;
          const data={version:meta.version,action};
          const info=[["대상",person.name],["안내",help.textContent]];
          for(const name of action==="correct"?["position","job_title"]:action==="transfer"?["dept_code"]:[]){
            const input=form.elements.namedItem(name);
            data[name]=input.value.trim();
            if(!data[name])return input.focus();
            info.push([lookup({position:"직급",job_title:"직책",dept_code:"주 부서"},name),
              name==="dept_code"?input.selectedOptions[0].textContent:data[name]]);
          }
          const signature=JSON.stringify(data);
          if(last!==signature){last=signature;key=crypto.randomUUID();}
          confirm(operations[action],info,"확인",async password=>{
            const ack=await api(path,{...data,request_id:key,password});
            const request=action==="rehire_review";
            check(ack.action===action && ack.status===(request?"review_required":"applied") && Number.isInteger(ack.version));
            form.remove();
            report.replaceChildren();
            try{
              const updated=await api("hires/"+person.id);
              check(updated.id===person.id);
              stage.replaceChildren();
              await hires();
              await hrRecord(updated,hrFacts(updated));
              const refreshed=$("#ob-record");
              check(refreshed && Number(refreshed.dataset.version)===ack.version);
              show(request?"동일인 확인을 요청했습니다. 별도 확인 후 처리됩니다.":"변경된 인사정보와 이력을 확인했습니다.");
            } catch {
              show("요청이 접수됐습니다. 다시 제출하지 말고 새로고침해 이력을 확인하세요.",true);
            }
          });
        };
      } else report.append(el("p","현재 상태에서는 인사 변경을 할 수 없습니다."));
      report.append(el("h2","인사 변경 이력"),table(["변경 내용","처리 일시","결과"],meta.history.map(h=>[
        lookup(operations,h.action),time(h.created_at),lookup({applied:"반영",review_required:"확인 요청"},h.status)]),"변경 이력이 없습니다."));
      report.dataset.version=String(meta.version);
    } catch {
      report.append(el("p","현재 인사 변경 및 이력 조회를 사용할 수 없습니다. 상세정보만 표시합니다."));
    }
  }
  function hrFacts(info){
    return [["성명",info.name],["사번",info.employee_no],["소속",unit(info)],["직급",info.position],["직책",info.job_title],
      ["상급자",info.manager_name],["입사일",info.hire_date || info.activation_date],["상태",lookup(states,info.status)],
      ["등록자",info.registered_by],["등록 일시",time(info.registered_at)]];
  }
  async function hires() {
    const data=await api("hires");
    check(Array.isArray(data.hires));
    const list=data.hires;
    const section=box(current==="jobs" ? "계정 생성 및 장애 관리" : current==="hr" ? "입사자 목록" : "등록 내역");
    const tools=el("div",undefined,"ob-tools");
    const filter=el("select");
    filter.setAttribute("aria-label","상태 선택");
    for (const [value,name] of Object.entries({"":"전체 상태",scheduled:"입사 예정",pending_setup:"최초 설정 대기",
      active:"사용 가능",inactive:"비활성",provisioning:"계정 생성 중",failed:"처리 실패",review_required:"확인 필요"})) {
      filter.add(new Option(name,value));
    }
    const result=el("div");
    tools.append(filter);
    if(current==="jobs")tools.append(button("조치 필요",()=>{filter.value="failed";render();}));
    section.append(tools,result);
    function render() {
      const records=list.filter(x=>!filter.value || x.status===filter.value);
      const rows=records.map(row=>{
        check(isId(row.id));
        return [row.name,unit(row),system ? row.login_id : lookup(roles,row.role),row.activation_date,badge(row.status),
          button("상세",async event=>{
            const trigger=event.currentTarget;
            trigger.disabled=true;
            try {
              const info=await api("hires/"+row.id);
              check(info.id===row.id);
              if(!trigger.isConnected)return;
              const facts=[["성명",info.name],["소속 부서",unit(info)],["로그인 ID",info.login_id],
                ["활성화 기준일",info.activation_date],["처리 상태",lookup(states,info.status)]];
              if(!system) facts.push(["직원 구분",lookup(roles,info.role)]);
              if(current==="hr" && hr()){
                $("#ob-record")?.remove();
                return await hrRecord(info,hrFacts(info));
              }
              if(info.status==="failed")facts.push(["조치","중복 등록하지 마세요. IT팀에서 계정 생성 장애를 확인해야 합니다."]);
              confirm("등록 정보",facts);
            } catch(e){if(trigger.isConnected)show(message(e),true);}
            finally {trigger.disabled=false;}
          })];
      });
      result.replaceChildren(table(["성명","소속 부서",system?"로그인 ID":"직원 구분","활성화 기준일","처리 상태","조회"],rows,"해당하는 등록 내역이 없습니다."));
    }
    filter.onchange=render;
    render();
    if(current==="hr")section.append(el("p","신규 등록 내역만 조회할 수 있습니다. 상세에서 권한과 재직 상태에 따라 인사정보를 변경할 수 있습니다."));
  }

  async function inbox() {
    const data=await api("notifications");
    check(Array.isArray(data.notifications));
    const audience=system ? "it":"hr";
    const seen=new Set();
    const items=data.notifications.filter(row=>{
      if(row.audience!==audience || !isId(row.id) || seen.has(row.id))return false;
      seen.add(row.id);
      return true;
    });
    const section=box(system?"기술 알림":"인사 알림");
    const unread=el("input"), label=el("label"), count=el("span");
    unread.type="checkbox";
    label.append(unread,el("span","미확인만 보기"));
    label.className="ob-tools";
    const toolbar=el("div",undefined,"ob-row");
    toolbar.append(count,label);
    section.append(toolbar);
    if(Number.isInteger(data.pending) && data.pending>0)
      section.append(el("p","전달 대기 "+data.pending+"건 · 새로고침으로 알림 전달만 다시 시도하세요."));
    let remaining=Number.isInteger(data.unread) ? data.unread : items.filter(item=>item.read!==true).length;
    const feed=el("div",undefined,"ob-feed");
    section.append(feed);
    function render() {
      count.textContent="미확인 "+remaining+"건"+(remaining>items.filter(x=>x.read!==true).length ? " · 더 보려면 읽음 처리 후 새로고침하세요.":"");
      feed.replaceChildren();
      for(const row of items) {
        if(unread.checked && row.read===true)continue;
        const d=row.details || {};
        const title=lookup({registered:"신규 입사자 등록",created:"계정 생성 완료",failed:"계정 생성 조치 필요"},row.kind,"계정 처리 안내");
        const panel=el("article",undefined,"ob-box"+(row.read===true?"":" ob-note"));
        const header=el("div",undefined,"ob-row");
        header.append(el("strong",title),el("p",time(row.created_at)));
        const statusLabel=row.kind==="created" && d.status==="provisioning"
          ? "활성화 대기" : lookup(states,d.status);
        const facts=[["성명",d.name],["소속 부서",unit(d)],["입사일",d.hire_date],["상태",statusLabel]];
        if(audience==="hr")facts.push(["사번",d.employee_no],["직급",d.position],["직책",d.job_title],
          ["상급자",d.manager_name],["등록자",d.registered_by],["등록 일시",time(d.registered_at)]);
        else {
          const authMode=mode(d.auth_mode);
          const ad=authMode==="AD";
          const failed=row.kind==="failed" || d.status==="failed" || (ad && d.ad_result==="failed");
          const unknown=ad && (typeof d.ad_result!=="string" || !Object.hasOwn(adResults,d.ad_result));
          facts.push(["로그인 ID",d.login_id],["인증 방식",authMode],
            ["기술 조치",failed ? "필요" : unknown ? "확인 필요" : "장애 보고 없음"]);
          // Directory creation does not establish that sign-in is enabled.
          if(ad)facts.push(["그룹·조직 단위 배치",unknown ? "확인 필요" : adResults[d.ad_result]]);
        }
        panel.append(header,details(facts));
        if(row.read===true)panel.append(el("p","읽음"));
        else panel.append(button("읽음 처리",async event=>{
          const trigger=event.currentTarget;
          trigger.disabled=true;
          try {
            const ack=await api("notifications/"+row.id+"/read",{});
            check(ack.status==="read");
            remaining=Math.max(0,remaining-1);
            row.read=true;
            render();
          } catch(err) {if(trigger.isConnected)show(message(err),true);}
          finally {trigger.disabled=false;}
        }));
        feed.append(panel);
      }
      if (!feed.childElementCount)feed.append(el("p","표시할 알림이 없습니다.","ob-empty"));
    }
    unread.onchange=render;
    render();
  }

  async function accounts() {
    const section=box("계정 및 보안");
    const tools=el("form",undefined,"ob-tools"), search=el("input");
    search.type="search";
    search.placeholder="이름 또는 로그인 ID";
    search.setAttribute("aria-label","계정 검색");
    search.maxLength=64;
    tools.append(search,el("button","검색"));
    const list=el("div");
    section.append(el("p","회사 인증 방식 · "+mode(ctx.auth_mode)),tools,list);
    let seq=0, pending;
    async function render(){
      const tick=++seq;
      list.replaceChildren(el("p","계정을 조회하고 있습니다."));
      const data=await api("accounts"+(search.value.trim()?"?query="+encodeURIComponent(search.value.trim()):""));
      if(tick!==seq || !list.isConnected)return;
      check(Array.isArray(data.accounts));
      const rows=data.accounts.map(row=>{
        check(isId(row.user_id));
        const actions=el("div",undefined,"ob-tools");
        const options=row.status==="active"?["lock"]:row.status==="locked"?["unlock"]:[];
        if(row.status==="active" && root.dataset.revoke==="yes")options.push("revoke-sessions");
        if(root.dataset.subject && row.user_id!==root.dataset.subject)for(const action of options) {
          const title={lock:"잠금",unlock:"잠금 해제","revoke-sessions":"세션 회수"}[action];
          actions.append(button(title,()=>confirm("계정 "+title,[["로그인 ID",row.login_id],["현재 상태",lookup(states,row.status)]],title,async password=>{
            const ack=await api("accounts/"+row.user_id+"/"+action,{password});
            const expected={lock:"locked",unlock:"active","revoke-sessions":"revoked"}[action];
            check(ack.status===expected);
            if(action==="revoke-sessions"){show("서버가 세션 회수 요청을 처리했습니다.");return;}
            pending={id:row.user_id,expected};
            await verify();
          })));
        }
        return [row.login_id,unit(row),lookup(roles,row.role,"회사 지정 역할"),badge(row.status),actions];
      });
      list.replaceChildren(table(["로그인 ID","소속 부서","역할","상태","계정 조치"],rows,"검색 결과가 없습니다."));
    }
    async function verify(){
      const item=pending;
      list.replaceChildren();
      try {
        const record=await api("accounts/"+item.id);
        check(record.user_id===item.id && record.status===item.expected);
        await render();
        pending=null;
        show("계정 상태를 확인했습니다. 현재 "+states[item.expected]+" 상태입니다.");
      } catch {
        if(!section.isConnected)return;
        show("변경 후 상태 확인이 필요합니다. 계정 변경을 다시 보내지 않고 조회만 재시도하세요.",true);
        list.replaceChildren(button("상태 다시 확인",e=>{e.currentTarget.disabled=true;verify();}));
      }
    }
    tools.onsubmit=e=>{e.preventDefault();if (!busy && !pending)render().catch(err=>show(message(err),true));};
    await render();
  }
  async function navigate(key) {
    if (!tabs.includes(key) || gone || busy)return;
    if(current==="new" && $("#hire-form") && Array.from($("#hire-form").elements).some(x=>x.name && x.value)
      && !window.confirm("입력 중인 내용을 버리고 이동할까요?"))return;
    if(dialog.open)close();
    current=key;
    controller?.abort();
    controller=new AbortController();
    const signal=controller.signal;
    history.replaceState(null,"","#"+key);
    $("#ob-title").textContent=labels[key];
    $("#ob-tabs").replaceChildren(...tabs.map(tab=>{
      const link=el("a",labels[tab]);
      link.href="#"+tab;
      if(tab===key)link.setAttribute("aria-current","page");
      link.onclick=e=>{e.preventDefault();if(tab!==current)navigate(tab);};
      return link;
    }));
    stage.replaceChildren();
    show("불러오고 있습니다.");
    try {
      if(key==="new")showForm();
      else if(key==="inbox")await inbox();
      else if(key==="systems")await accounts();
      else await hires();
      if(!signal.aborted && !$("#hire-form button:disabled"))show();
    } catch(e) {if(!signal.aborted){stage.replaceChildren();show(message(e),true);}}
  }
  async function init(){
    const refresh=$("#ob-refresh");
    if(busy || gone || refresh.disabled)return;
    if(current==="new" && $("#hire-form") && Array.from($("#hire-form").elements).some(x=>x.name && x.value)
      && !window.confirm("입력 중인 내용을 버리고 새로고침할까요?"))return;
    controller?.abort();
    controller=new AbortController();
    refresh.disabled=true;
    stage.replaceChildren();
    $("#ob-tabs").replaceChildren();
    show("권한과 소속을 확인하고 있습니다.");
    try {
      ctx=await api("hires/context");
      ctx.departments={...JSON.parse(root.dataset.departments || "{}"),...ctx.departments};
      tabs=[];
      if(system && ctx.can_it===true)tabs.push("systems","jobs","inbox");
      if(actor==="dept_manager" && ctx.can_register===true)tabs.push("new","status");
      if(hr())tabs.push("hr","inbox");
      check(tabs.length && mode(ctx.auth_mode)!=="확인 필요");
      $("#ob-unit").textContent=system?"시스템 관리":unit(ctx)+" · "+(hr()?"인사 관리":"부서 관리");
      const key=location.hash.slice(1);
      await navigate(tabs.includes(key)?key:tabs[0]);
    } catch(e) {if(!gone)show(message(e),true);}
    finally{refresh.disabled=false;}
  }
  function clean(){
    gone=true;
    controller?.abort();
    draftKey=draftSignature=ctx=operation=null;
    secret.value="";
    root.replaceChildren();
  }
  document.addEventListener("upmutok:session-change",clean,{once:true});
  window.addEventListener("pagehide",clean,{once:true});
  $("#ob-refresh").onclick=init;
  init();
}
if(root)start();
