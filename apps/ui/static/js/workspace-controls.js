/* The existing menu owns open/close and Escape. Keep keyboard focus inside
   the profile dialog, then return to the visible menu trigger. */
(() => {
  // Browser zoom or resizing can turn the desktop sidebar into an overlay.
  // Only restore a panel that was automatically collapsed on this crossing.
  const sidebar = document.getElementById("app-sidebar");
  const toggle = document.getElementById("sidebar-toggle");
  if (sidebar && toggle) {
    let restoreWide = false;
    const compact = window.matchMedia("(max-width: 720px)");
    toggle.addEventListener("click", () => { restoreWide = false; });
    compact.addEventListener("change", ({matches}) => {
      if (matches) restoreWide = !sidebar.classList.contains("is-collapsed");
      if (!restoreWide) return;
      sidebar.classList.toggle("is-collapsed", matches);
      toggle.setAttribute("aria-expanded", String(!matches));
      if (!matches) restoreWide = false;
    });
  }

  const profile = document.getElementById("profile-modal");
  const trigger = document.getElementById("user-card-btn");
  if (profile && trigger) {
    const actions = () => [...profile.querySelectorAll("button:enabled")]
      .filter(button => button.getClientRects().length);
    new MutationObserver(() => {
      if (profile.hidden) {
        if (!document.hidden && trigger.getClientRects().length) trigger.focus();
      } else {
        trigger.setAttribute("aria-expanded", "false");
        actions()[0]?.focus();
      }
    }).observe(profile, {attributes: true, attributeFilter: ["hidden"]});

    profile.addEventListener("keydown", event => {
      if (event.key !== "Tab") return;
      const buttons = actions();
      const first = buttons[0];
      const last = buttons[buttons.length - 1];
      if (event.target === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    });
  }

  // Only the optional question desk owns its file and object URL. Reuse its
  // cancel action so pending previews and zoom dialogs are cleared together.
  const capture = document.getElementById("capture-tools");
  if (capture) {
    const discard = () => {
      if (capture.hasAttribute("data-attached")) {
        capture.querySelector("#capture-cancel")?.click();
      }
    };
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) discard();
    });
    document.addEventListener("upmutok:session-change", discard);
  }
})();
