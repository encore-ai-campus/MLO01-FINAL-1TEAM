"use strict";

/* 업무톡 외부 그룹웨어 임베드 위젯 로더
 * 외부 그룹웨어 HTML에 <script src="https://<upmutok-host>/ui/static/js/embed-widget.js" defer></script> 삽입 시 동작.
 */
(function () {
  if (document.getElementById("upmutok-embed-root")) return;
  const scriptEl = document.currentScript;
  let parsedOrigin;
  try {
    parsedOrigin = new URL(scriptEl ? scriptEl.src : window.location.href);
  } catch {
    return;
  }
  if (parsedOrigin.protocol !== "https:" && parsedOrigin.protocol !== "http:") return;
  const origin = parsedOrigin.origin;

  const host = document.createElement("div");
  host.id = "upmutok-embed-root";
  const shadow = host.attachShadow({ mode: "open" });

  shadow.innerHTML = `
    <style>
      .wrap { position: fixed; right: 28px; bottom: 72px; display: flex; align-items: center; gap: 10px; z-index: 2147483000; font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif; }
      .tip { padding: 8px 14px; border-radius: 999px; background: #111827; color: #fff; font-size: 12.5px; font-weight: 600; white-space: nowrap; box-shadow: 0 10px 30px rgba(17,24,39,.18); opacity: 0; transform: translateX(8px); pointer-events: none; transition: opacity .14s ease, transform .14s ease; }
      .wrap:hover .tip, .wrap:focus-within .tip { opacity: 1; transform: translateX(0); }
      .fab { width: 54px; height: 54px; border-radius: 50%; border: 2px solid #111827; background: #fff; box-shadow: 0 10px 30px rgba(17,24,39,.18); cursor: pointer; display: inline-flex; align-items: center; justify-content: center; padding: 4px; }
      .fab img { width: 40px; height: 40px; object-fit: contain; }
      .panel { position: fixed; right: 28px; bottom: 72px; width: 420px; max-width: calc(100vw - 32px); height: 600px; max-height: calc(100vh - 140px); background: #fff; border: 1px solid #d1d5db; border-radius: 14px; box-shadow: 0 24px 60px rgba(17,24,39,.24); overflow: hidden; display: flex; flex-direction: column; z-index: 2147483001; }
      .panel[hidden], .wrap[hidden] { display: none; }
      .head { height: 44px; padding: 0 14px; border-bottom: 1px solid #e5e7eb; display: flex; align-items: center; justify-content: space-between; font-size: 13px; font-weight: 700; color: #111827; }
      .close { width: 28px; height: 28px; border-radius: 6px; border: 0; background: #f3f4f6; cursor: pointer; font-size: 13px; }
      iframe { flex: 1; width: 100%; border: 0; }
    </style>
    <div class="wrap" id="wrap">
      <span class="tip" role="tooltip">업무톡에 규정 물어보기</span>
      <button type="button" class="fab" id="fab" aria-label="업무톡 규정 위젯 열기">
        <img id="fab-img" alt="">
      </button>
    </div>
    <section class="panel" id="panel" hidden>
      <div class="head">
        <span>업무톡 · 사내 규정 검색</span>
        <button type="button" class="close" id="close" aria-label="닫기">✕</button>
      </div>
      <iframe id="frame" title="업무톡 사내 규정 검색"></iframe>
    </section>
  `;

  document.body.appendChild(host);
  const wrap = shadow.getElementById("wrap");
  const fab = shadow.getElementById("fab");
  const fabImg = shadow.getElementById("fab-img");
  if (fabImg) fabImg.src = `${origin}/ui/static/images/question-desk-mascot-logo.png`;
  const panel = shadow.getElementById("panel");
  const closeBtn = shadow.getElementById("close");
  const frame = shadow.getElementById("frame");

  fab.addEventListener("click", () => {
    if (!frame.src) frame.src = `${origin}/ui`;
    wrap.hidden = true;
    panel.hidden = false;
  });
  closeBtn.addEventListener("click", () => {
    panel.hidden = true;
    wrap.hidden = false;
  });
})();
