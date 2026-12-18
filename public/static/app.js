// Minimal progressive enhancement. Every form also works without JS.

// Confirm dialogs for destructive forms: <form data-confirm="...">
document.addEventListener("submit", (e) => {
  const f = e.target;
  if (f.dataset.confirm && !confirm(f.dataset.confirm)) e.preventDefault();
});

// Present/Absent/Cancelled segmented control: save in the background, no page reload.
function applyStatus(form, status) {
  form.dataset.status = status;
  for (const b of form.querySelectorAll("button")) {
    const on = b.dataset.mark === status;
    b.classList.toggle("on", on);
    b.value = on ? "" : b.dataset.mark; // tapping the selected option again clears it
  }
}

document.addEventListener("submit", (e) => {
  const form = e.target;
  if (!form.classList.contains("seg") || e.defaultPrevented) return;
  e.preventDefault();
  const btn = e.submitter;
  if (!btn) return;
  const status = btn.value, before = form.dataset.status;
  const body = new FormData(form);
  body.set("status", status);
  applyStatus(form, status); // optimistic
  form.classList.add("busy");
  // Chain requests per slot so rapid taps are saved in order.
  form._queue = (form._queue || Promise.resolve()).then(() =>
    fetch(form.action, { method: "POST", body, headers: { Accept: "application/json" } })
      .then((r) => { if (!r.ok) throw new Error(r.status); })
      .catch(() => {
        applyStatus(form, before);
        alert("Couldn't save that — check your connection and try again.");
      })
      .finally(() => form.classList.remove("busy"))
  );
});

// Day navigator: date picker jump + arrow keys.
const jump = document.getElementById("jump");
if (jump) {
  jump.addEventListener("change", () => {
    if (jump.value) location.href = "?date=" + jump.value;
  });
  document.addEventListener("keydown", (e) => {
    if (e.target.closest("input, textarea")) return;
    const link = document.getElementById(e.key === "ArrowLeft" ? "prev" : e.key === "ArrowRight" ? "next" : "");
    if (link) location.href = link.href;
  });
}
