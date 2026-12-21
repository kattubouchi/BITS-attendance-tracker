// Minimal progressive enhancement. Marking also works without JS; the timetable popup needs it.

// Confirm dialogs for destructive forms: <form data-confirm="..."> (or on a button)
document.addEventListener("submit", (e) => {
  const msg = e.submitter?.dataset.confirm || e.target.dataset.confirm;
  if (msg && !confirm(msg)) e.preventDefault();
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

// Timetable grid: one popup for adding, editing and deleting a class.
const sheet = document.getElementById("slot-dialog");
if (sheet) {
  const form = sheet.querySelector("form"), f = form.elements;
  const $ = (id) => document.getElementById(id);
  const types = [...form.querySelectorAll("[name=class_type]")];
  let single = false; // adding where only one hour is free, so no practicals

  // "Monday, 2:00 – 3:50" for the slot(s) the class will take
  const describe = () => {
    const h = Number(f.hour.value), last = h + (f.class_type.value === "practical" ? 1 : 0);
    const t = (n, m) => (n > 12 ? n - 12 : n) + ":" + m;
    $("slot-when").textContent = f.weekday.value && f.hour.value
      ? `${f.weekday.selectedOptions[0].text}, ${t(h, "00")} – ${t(last, "50")}` : "Pick a day and time";
  };

  document.addEventListener("click", (e) => {
    const cell = e.target.closest("button[data-hour]");
    if (!cell) return;
    const d = cell.dataset, editing = Boolean(d.id);
    f.id.value = d.id || "";
    f.subject.value = d.subject || "";
    f.weekday.value = d.day; // stays empty if the class isn't on a grid day/time,
    f.hour.value = d.hour;   // so a new one has to be picked before saving
    single = !editing && d.fitsTwo === "0";
    types.forEach((r) => {
      r.checked = r.value === (d.type || "lecture");
      r.disabled = single && r.value === "practical";
    });
    $("slot-note").hidden = !single;
    $("slot-title").textContent = editing ? "Edit class" : "Add a class";
    $("slot-save").textContent = editing ? "Save" : "Add";
    $("slot-move").hidden = !editing;
    $("slot-delete").hidden = !editing;
    $("slot-delete").formAction = `/timetable/${d.id}/delete`;
    describe();
    sheet.showModal();
    if (!editing) f.subject.focus();
  });
  form.addEventListener("change", describe);
  form.addEventListener("click", (e) => {
    if (e.target.dataset.pick) f.subject.value = e.target.dataset.pick;
  });
  $("slot-cancel").addEventListener("click", () => sheet.close());
  sheet.addEventListener("click", (e) => { if (e.target === sheet) sheet.close(); }); // tap outside
}
