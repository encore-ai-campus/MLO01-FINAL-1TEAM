// Retrieve the signed-in user's own record only when they open the profile.
const panel=document.getElementById("hire-profile");
const menu=panel?.closest("details");
let current;
async function load() {
  current?.abort();
  panel.replaceChildren();
  if(!menu.open)return;
  const controller=current=new AbortController();
  try{
    const res=await fetch((panel.dataset.api || "/account-api")+"/hires/me",{cache:"no-store",redirect:"error",mode:"same-origin",
      signal:AbortSignal.any([controller.signal,AbortSignal.timeout(10000)])});
    if(!res.ok)throw new Error();
    const me=await res.json();
    if(!menu.open || controller.signal.aborted)return;
    for(const [title,value] of [["로그인 ID",me.login_id],["상급자",me.manager_name],["직책",me.job_title],["입사일",me.hire_date]]){
      if(typeof value!=="string" || !value.trim())continue;
      const row=document.createElement("p");
      row.textContent=title+" · "+value;
      panel.append(row);
    }
  } catch { if(menu.open && !controller.signal.aborted)panel.textContent="소속 정보를 확인할 수 없습니다. 다시 열어 주세요."; }
}
if(menu){
  const reset=()=>{current?.abort();menu.open=false;panel.replaceChildren();};
  menu.addEventListener("toggle",load);
  window.addEventListener("pagehide",reset);
  document.addEventListener("upmutok:session-change",reset);
  if(menu.open)load();
}
