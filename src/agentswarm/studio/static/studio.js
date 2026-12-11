// The studio's few behaviours: parts of a page that refresh while a step runs, the cost plan as the form
// changes, the drop zone, and a confirmation before a step that can't be undone.
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function refresh(element) {
  // data-refresh: the URL of the part; data-replace="outer" when the part answers with the element itself
  const every = Number(element.dataset.every || 3000);
  setTimeout(async () => {
    if (!document.body.contains(element)) return;
    if (element.contains(document.activeElement) && document.activeElement !== document.body) {
      return refresh(element); // never replace a field someone is typing in
    }
    try {
      const reply = await fetch(element.dataset.refresh);
      if (reply.ok) {
        const text = await reply.text();
        if (element.dataset.replace === "outer") {
          const holder = document.createElement("div");
          holder.innerHTML = text;
          const fresh = holder.firstElementChild;
          element.replaceWith(fresh);
          wire(fresh); // refreshes on only while the run is busy
        } else {
          element.innerHTML = text;
          wire(element);
          refresh(element);
        }
        return;
      }
    } catch (error) { /* the studio restarting: try again */ }
    refresh(element);
  }, every);
}

function watch(element) {
  // data-watch: a page left open at a pause reloads once the run has moved on, as when it was answered in
  // another tab (the user, 2026-12-11: a stale page still asked for sources already approved)
  setTimeout(async () => {
    if (!document.body.contains(element)) return;
    try {
      const reply = await fetch(element.dataset.watch);
      if (reply.ok && (await reply.text()) !== element.dataset.moment) return location.reload();
    } catch (error) { /* the studio restarting: try again */ }
    watch(element);
  }, 5000);
}

function plan(form) {
  const box = document.querySelector(`[data-plan-of="${form.id}"]`);
  if (!box) return;
  let timer = null;
  const update = () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const query = new URLSearchParams({ words: form.words.value, budget: form.budget.value });
      const reply = await fetch("/plan?" + query);
      if (reply.ok) box.innerHTML = await reply.text();
    }, 200);
  };
  form.words.addEventListener("input", update);
  form.budget.addEventListener("input", update);
}

function slug(input) {
  const source = input.form.elements[input.dataset.slugOf];
  const update = () => {
    const name = source.value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "");
    input.placeholder = name || "from the topic";
  };
  source.addEventListener("input", update);
  update();
}

function drop(form) {
  const input = form.querySelector("input[type=file]");
  // sending: the files go up and each arXiv paper's record is looked up, which takes a while; the box says
  // so and takes no more files (2026-11-25: with nothing shown, the papers were dropped two or three times)
  const send = () => {
    if (form.classList.contains("sending")) return;
    const count = input.files.length;
    form.classList.add("sending");
    form.querySelector("label").innerHTML =
      `<b><span class="spinner" aria-hidden="true"></span> Adding ${count} file${count === 1 ? "" : "s"}…</b>` +
      "<span>Uploading, then looking up each arXiv paper's record. This can take a minute; the page reloads when it is done.</span>";
    waiting();
    form.submit();
  };
  input.addEventListener("change", () => input.files.length && send());
  ["dragenter", "dragover"].forEach((type) => form.addEventListener(type, (event) => { event.preventDefault(); if (!form.classList.contains("sending")) form.classList.add("over"); }));
  ["dragleave", "drop"].forEach((type) => form.addEventListener(type, () => form.classList.remove("over")));
  form.addEventListener("drop", (event) => {
    event.preventDefault();
    if (form.classList.contains("sending")) return;
    if (event.dataTransfer.files.length) { input.files = event.dataTransfer.files; send(); }
  });
}

function changes(box) {
  // the publishing pause's changes: a row each, added and taken out here; one row to start with
  const rows = box.querySelector(".change-rows"), row = box.querySelector("template");
  const add = () => rows.appendChild(row.content.cloneNode(true));
  box.querySelector("[data-add-change]").addEventListener("click", add);
  rows.addEventListener("click", (event) => {
    const button = event.target.closest("[data-remove-change]");
    if (button) button.closest(".change").replaceWith();
  });
  add();
}

function wire(root = document) {
  if (root !== document && root.matches("[data-refresh]")) refresh(root);
  $$("[data-refresh]", root).forEach(refresh);
  if (root !== document && root.matches("[data-watch]")) watch(root);
  $$("[data-watch]", root).forEach(watch);
  $$("input[data-slug-of]", root).forEach(slug);
  $$("form.drop", root).forEach(drop);
  $$("[data-changes]", root).forEach(changes);
  if (root === document) $$("form#new").forEach(plan);
}

// Waiting is shown, always: a bar along the top and "Loading…" in the corner from a fifth of a second after a
// link or a button is pressed until the next page arrives (the user, 2026-11-25: "To wait a bit is ok, but to
// not know that you are waiting is not")
let pending = null;
function waiting() {
  clearTimeout(pending);
  pending = setTimeout(() => document.body.classList.add("loading"), 200);
}
window.addEventListener("pageshow", () => { clearTimeout(pending); document.body.classList.remove("loading"); });

// A step that can't be undone asks in the page, not in a browser dialog: the first press arms the button and
// says what it will do, a second press within a while goes ahead (2026-12-09: the Claude app's browser pane
// answers every confirm() with Cancel, so Publish and Continue from here did nothing there)
const ARMED_FOR = 10000;
function arm(button) {
  const note = document.createElement("p");
  note.className = "confirm-note";
  note.textContent = button.dataset.confirm + " Press again to go ahead.";
  const label = button.textContent;
  button.classList.add("armed");
  button.textContent = "Press again: " + label.trim();
  button.after(note);
  const disarm = () => { button.classList.remove("armed"); button.textContent = label; note.replaceWith(); };
  button.disarm = setTimeout(disarm, ARMED_FOR);
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-confirm]");
  if (button && !button.classList.contains("armed")) { event.preventDefault(); arm(button); return; }
  const link = event.target.closest("a[href]");
  if (!link || event.defaultPrevented || link.target === "_blank" || event.metaKey || event.ctrlKey || event.shiftKey) return;
  if (link.origin !== location.origin || link.getAttribute("href").startsWith("#")) return;
  waiting();
});
document.addEventListener("submit", (event) => {
  if (event.defaultPrevented) return;
  waiting();
  // one press is one answer: a second press while the page loads would answer twice
  const button = event.submitter;
  if (button) setTimeout(() => { button.disabled = true; }, 0);
});
wire();
