// Small progressive enhancements. The dashboard works without JavaScript.
(function () {
  "use strict";

  // Copy buttons next to each field.
  document.addEventListener("click", function (e) {
    const btn = e.target.closest(".copy");
    if (!btn) return;
    navigator.clipboard.writeText(btn.dataset.copy || "").then(function () {
      const old = btn.textContent;
      btn.textContent = "copied";
      setTimeout(function () { btn.textContent = old; }, 1200);
    });
  });

  // Track unsaved edits so background reloads never throw them away.
  let dirty = false;
  document.addEventListener("input", function () { dirty = true; });
  document.addEventListener("submit", function () { dirty = false; });

  function toast(text) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = text;
    el.classList.remove("hidden");
    setTimeout(function () { el.classList.add("hidden"); }, 6000);
  }

  // Notification badge: poll every 20 s, toast when something new arrives.
  const bell = document.getElementById("bell");
  let lastCount = bell ? parseInt(bell.textContent || "0", 10) : 0;
  function pollNotifications() {
    fetch("/api/notifications/unread", { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !bell) return;
        bell.textContent = data.count;
        bell.classList.toggle("hidden", data.count === 0);
        if (data.count > lastCount && data.items.length) {
          toast("🔔 " + data.items[0].title);
          document.title = "(" + data.count + ") " + document.title.replace(/^\(\d+\) /, "");
        }
        lastCount = data.count;
      })
      .catch(function () {});
  }
  setInterval(pollNotifications, 20000);

  // Job page: reload when background work for this job finishes.
  const jp = document.getElementById("jobpage");
  if (jp && parseInt(jp.dataset.pending, 10) > 0) {
    const id = jp.dataset.job;
    const timer = setInterval(function () {
      fetch("/api/jobs/" + id + "/pending", { cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d.pending === 0) {
            clearInterval(timer);
            if (!dirty) location.reload();
            else toast("Background work finished. Save your edits, then reload.");
          }
        })
        .catch(function () {});
    }, 4000);
  }
})();
