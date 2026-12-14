const menuToggle = document.querySelector("#menuToggle");
const sidebar = document.querySelector("#sidebar");

if (menuToggle && sidebar) {
  menuToggle.addEventListener("click", () => sidebar.classList.toggle("open"));
  document.addEventListener("click", (event) => {
    if (window.innerWidth <= 780 && !sidebar.contains(event.target) && !menuToggle.contains(event.target)) {
      sidebar.classList.remove("open");
    }
  });
}

const attendanceActive = document.querySelector('meta[name="attendance-active"]')?.content === "true";
const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;

if (attendanceActive && csrfToken) {
  let activityPending = false;
  let lastSent = 0;
  const sendActivity = () => {
    if (Date.now() - lastSent < 15000) return;
    activityPending = false;
    lastSent = Date.now();
    fetch("/attendance/activity", {
      method: "POST",
      credentials: "same-origin",
      keepalive: true,
      headers: { "X-CSRFToken": csrfToken },
    }).catch(() => {
      if (Date.now() - lastSent < 120000) activityPending = true;
    });
  };
  const markActive = () => {
    activityPending = true;
    sendActivity();
  };
  ["pointerdown", "pointermove", "keydown", "touchstart", "scroll"].forEach((eventName) => {
    document.addEventListener(eventName, markActive, { passive: true });
  });

  window.setInterval(() => {
    if (!activityPending || document.visibilityState !== "visible") return;
    sendActivity();
  }, 30000);
}

document.addEventListener("click", (event) => {
  const removeField = event.target.closest(".template-remove-field");
  if (removeField) {
    const container = removeField.form.querySelector(".template-fields");
    const rows = container.querySelectorAll(".template-field-row");
    const row = removeField.closest(".template-field-row");
    if (rows.length === 1) {
      row.querySelectorAll("input").forEach((input) => {
        input.value = "";
      });
    } else {
      row.remove();
    }
    return;
  }

  const addField = event.target.closest(".template-add-field");
  if (!addField) return;
  const container = addField.form.querySelector(".template-fields");
  const row = container.querySelector(".template-field-row").cloneNode(true);
  row.querySelectorAll("input").forEach((input) => {
    input.value = "";
  });
  container.append(row);
});

document.addEventListener('click', function (event) {
  if (event.target.closest('[data-print]')) { window.print(); }
});


/* ===================== UI v2 behaviours (CSP-safe: no inline JS) ===================== */
(() => {
  // mobile menu: aria + backdrop
  const toggle = document.querySelector("#menuToggle"), side = document.querySelector("#sidebar"), back = document.querySelector("#sidebarBackdrop");
  if (toggle && side) {
    toggle.addEventListener("click", () => toggle.setAttribute("aria-expanded", side.classList.contains("open") ? "true" : "false"));
    back?.addEventListener("click", () => { side.classList.remove("open"); toggle.setAttribute("aria-expanded", "false"); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") { side.classList.remove("open"); toggle.setAttribute("aria-expanded", "false"); } });
  }

  // remember which sidebar groups are collapsed; keep the group with the active link open
  document.querySelectorAll(".nav-group").forEach((g) => {
    const key = "nav:" + g.dataset.group;
    if (localStorage.getItem(key) === "closed" && !g.querySelector("a.active")) g.removeAttribute("open");
    g.addEventListener("toggle", () => localStorage.setItem(key, g.open ? "open" : "closed"));
  });
  document.querySelector(".nav-links a.active")?.scrollIntoView({ block: "nearest" });

  // flash messages: dismiss + auto-hide successes
  document.querySelectorAll(".flash").forEach((f) => {
    f.querySelector(".flash-close")?.addEventListener("click", () => f.remove());
    if (f.classList.contains("success")) setTimeout(() => f.remove(), 7000);
  });

  // confirmation for risky actions: <button data-confirm="...">
  document.addEventListener("click", (e) => {
    const el = e.target.closest("[data-confirm]");
    if (el && !window.confirm(el.dataset.confirm)) { e.preventDefault(); e.stopPropagation(); }
  }, true);

  // prevent double submits (duplicate sales / invoices / payments) and show a busy state
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (e.defaultPrevented || form.dataset.noLock !== undefined || (form.method || "").toLowerCase() !== "post") return;
    if (form.dataset.submitted) { e.preventDefault(); return; }
    form.dataset.submitted = "1";
    const btn = e.submitter || form.querySelector("button:not([type=button])");
    btn?.classList.add("is-busy");
    setTimeout(() => { delete form.dataset.submitted; btn?.classList.remove("is-busy"); }, 8000);
  });
  window.addEventListener("pageshow", () => document.querySelectorAll("form[data-submitted]").forEach((f) => { delete f.dataset.submitted; f.querySelectorAll(".is-busy").forEach((b) => b.classList.remove("is-busy")); }));

  // password show/hide
  document.querySelectorAll("input[type=password]").forEach((input) => {
    if (input.dataset.noToggle !== undefined || input.closest(".pw-wrap")) return;
    const wrap = document.createElement("span"); wrap.className = "pw-wrap";
    input.parentNode.insertBefore(wrap, input); wrap.appendChild(input);
    const b = document.createElement("button"); b.type = "button"; b.className = "pw-toggle"; b.textContent = "إظهار"; b.setAttribute("aria-label", "إظهار كلمة المرور");
    b.addEventListener("click", () => { const show = input.type === "password"; input.type = show ? "text" : "password"; b.textContent = show ? "إخفاء" : "إظهار"; });
    wrap.appendChild(b);
  });

  // live table / list filter: <input data-filter="#tableId"> (rows or [data-filter-item])
  const norm = (t) => (t || "").toLowerCase().normalize("NFKD").replace(/[\u064B-\u065F]/g, "").replace(/[أإآ]/g, "ا").replace(/ى/g, "ي").replace(/ة/g, "ه");
  document.querySelectorAll("input[data-filter]").forEach((input) => {
    const scope = document.querySelector(input.dataset.filter);
    if (!scope) return;
    const items = () => scope.matches("table") ? [...scope.tBodies[0].rows] : [...scope.querySelectorAll("[data-filter-item]")];
    const counter = input.parentElement.querySelector(".filter-count");
    const empty = scope.parentElement.querySelector("[data-filter-empty]");
    const run = () => {
      const q = norm(input.value.trim()); let shown = 0;
      items().forEach((row) => { const ok = !q || norm(row.textContent).includes(q); row.hidden = !ok; if (ok) shown++; });
      if (counter) counter.textContent = q ? shown + " نتيجة" : "";
      if (empty) empty.style.display = shown ? "none" : "block";
    };
    input.addEventListener("input", run);
  });

  // POS cart
  const pos = document.querySelector("[data-pos]");
  if (pos) {
    const lines = pos.querySelector("[data-lines]"), tpl = document.querySelector("#lineTemplate");
    const fmt = (n) => n.toFixed(2);
    const recalc = () => {
      let total = 0, count = 0;
      lines.querySelectorAll("[data-line]").forEach((l) => {
        const opt = l.querySelector("[data-drug]").selectedOptions[0], qty = parseFloat(l.querySelector("[data-qty]").value) || 0;
        const price = parseFloat(opt?.dataset.price || "0"), stock = parseFloat(opt?.dataset.stock || "0");
        const note = l.querySelector("[data-stock-note]");
        if (opt && opt.value) { note.textContent = "المتاح: " + stock; note.classList.toggle("low", qty > stock); }
        else note.textContent = "";
        const sub = opt && opt.value ? price * qty : 0;
        l.querySelector("[data-line-total]").textContent = opt && opt.value && qty ? fmt(sub) : "—";
        if (opt && opt.value && qty) { total += sub; count++; }
      });
      pos.querySelector("[data-grand]").textContent = fmt(total);
      pos.querySelector("[data-count]").textContent = count;
    };
    const add = (focus) => { lines.appendChild(tpl.content.cloneNode(true)); if (focus) lines.lastElementChild.querySelector("[data-barcode]").focus(); recalc(); };
    pos.querySelector("[data-add-line]").addEventListener("click", () => add(true));
    for (let i = 0; i < 3; i++) add(false);
    lines.addEventListener("input", recalc); lines.addEventListener("change", recalc);
    lines.addEventListener("click", (e) => {
      if (e.target.closest("[data-remove]")) { const l = e.target.closest("[data-line]"); if (lines.children.length > 1) l.remove(); else l.querySelectorAll("input,select").forEach((x) => (x.value = "")); recalc(); }
    });
    // scanner: Enter in the barcode box picks the drug, sets qty 1 and moves to the next line
    lines.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      if (e.target.matches("[data-barcode]")) {
        e.preventDefault();
        const l = e.target.closest("[data-line]"), code = e.target.value.trim(); if (!code) return;
        const opt = [...l.querySelector("[data-drug]").options].find((o) => o.dataset.barcode === code);
        if (!opt) { e.target.setCustomValidity("باركود غير معروف"); e.target.reportValidity(); e.target.setCustomValidity(""); e.target.select(); return; }
        l.querySelector("[data-drug]").value = opt.value; e.target.value = "";
        const q = l.querySelector("[data-qty]"); q.value = q.value || "1"; recalc(); add(true);
      } else if (e.target.matches("[data-qty]")) { e.preventDefault(); add(true); }
    });
    pos.addEventListener("submit", (e) => {
      if (![...lines.querySelectorAll("[data-drug]")].some((s) => s.value)) { e.preventDefault(); alert("أضف صنفاً واحداً على الأقل."); }
    });
    lines.querySelector("[data-barcode]")?.focus();
  }
})();

// Settings page: colour pickers, presets and live preview (no inline scripts allowed by CSP)
(() => {
  const form = document.querySelector("form [data-pv='primary']")?.closest("form");
  if (!form) return;
  const pv = document.getElementById("pv"), hex = /^#[0-9a-fA-F]{6}$/;
  const field = (n) => form.querySelector(`[name="${n}"]`);
  const render = () => {
    const p = field("primary_color").value, a = field("accent_color").value;
    if (hex.test(p)) pv.style.setProperty("--teal", p);
    if (hex.test(a)) pv.style.setProperty("--accent", a);
    const name = field("brand_name").value.trim();
    if (name) { document.getElementById("pvName").textContent = name; const m = document.getElementById("pvMark"); if (!m.querySelector("img")) m.textContent = name[0]; }
    document.getElementById("pvTag").textContent = field("tagline").value.trim() || "منصة إدارة المنشآت الطبية";
    pv.style.borderRadius = {sharp: "4px", rounded: "12px", pill: "20px"}[field("corner_style").value] || "12px";
    pv.style.background = field("color_scheme").value === "dark" ? "#18252a" : "";
    pv.style.color = field("color_scheme").value === "dark" ? "#e7eef0" : "";
  };
  form.querySelectorAll("[data-color-for]").forEach((picker) => picker.addEventListener("input", () => { field(picker.dataset.colorFor).value = picker.value; render(); }));
  form.querySelectorAll("[data-pv]").forEach((el) => el.addEventListener("input", () => {
    ["primary_color", "accent_color"].forEach((n) => { const v = field(n).value, p = form.querySelector(`[data-color-for="${n}"]`); if (hex.test(v)) p.value = v; });
    render();
  }));
  form.querySelectorAll("[data-preset]").forEach((b) => b.addEventListener("click", () => {
    const [p, a] = b.dataset.preset.split("|"); field("primary_color").value = p; field("accent_color").value = a;
    form.querySelector('[data-color-for="primary_color"]').value = p; form.querySelector('[data-color-for="accent_color"]').value = a; render();
  }));
  const file = form.querySelector('input[type=file]');
  file?.addEventListener("change", () => { const f = file.files[0]; if (!f) return; const r = new FileReader(); r.onload = () => { const m = document.getElementById("pvMark"); m.classList.add("has-logo"); m.innerHTML = ""; const i = document.createElement("img"); i.src = r.result; i.alt = ""; m.appendChild(i); }; r.readAsDataURL(f); });
})();
