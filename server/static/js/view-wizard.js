/* New file wizard: 1 what to make, 2 brand + date, 3 upload files, 4 make file. */
(function () {
  "use strict";
  var CF = window.CF, h = CF.h;

  var KIND_INFO = {
    previous: { title: "Last CIBIL file", multi: false,
      help: "The file you last uploaded to CIBIL for this brand. Exactly one file." },
    disbursal: { title: "Disbursal export", multi: true,
      help: "Loans disbursed. If the export is split into several files, add all of them." },
    collections: { title: "Collection export", multi: true,
      help: "Payments received. If the export is split into several files, add all of them." },
    addresses: { title: "CIBIL data / address report", multi: true,
      help: "Customer address and ID details. Add all the files you have." }
  };
  var MAX_PER_KIND = 20;
  var uid = 0;
  var W = null, root = null, brandsCache = null, cycleInfo = null, dragGuard = false;

  function fresh() {
    return { step: 1, goal: null, brand: null, nb: { name: "", prefixes: "", suffix: "" }, member_id: "", short_name: "",
      date: "", sample: "", picked: null,
      files: { previous: [], disbursal: [], collections: [], addresses: [] },
      generating: false, t0: 0, error: null };
  }
  CF.wizardReset = function () { W = fresh(); };

  function kindsNeeded() { return W.goal === "first" ? ["disbursal", "collections", "addresses"] : ["previous", "disbursal", "collections", "addresses"]; }
  function brandLabel(k) {
    var b = (brandsCache || []).filter(function (x) { return x.key === k; })[0];
    return b ? b.label : k;
  }
  function isOther() { return W.brand === "_other"; }
  function knownBrandKey() { return W.brand && W.brand !== "_other" ? W.brand : ""; }

  // ------------------------------------------------------------ validation
  function today() { return CF.isoDate(new Date()); }
  function dateProblem() {
    if (!W.date) return "Pick the reporting date.";
    if (W.date >= today()) return "The reporting date must be before today.";
    if (!CF.cycleOf(W.date)) return "This date is not a reporting date. Use the 9th, 16th, 23rd or the last day of the month.";
    return null;
  }
  function step2Problem() {
    if (!W.brand) return "Choose the brand.";
    if (W.goal === "first") {
      if (isOther()) {
        if (!W.nb.name.trim()) return "Enter the brand name.";
        var pf = prefixList();
        if (!pf.length || !pf.every(function (p) { return /^[A-Z]{2,6}$/.test(p); })) return "Enter the loan-number prefix as 2 to 6 letters, for example ABC.";
        if (W.nb.suffix.trim() && !/^[A-Za-z0-9]{1,10}$/.test(W.nb.suffix.trim())) return "File-name code: letters or digits only, up to 10 (or leave it blank).";
      }
      if (!/^[A-Za-z0-9]{10}$/.test(W.member_id.trim())) return "CIBIL member ID must be exactly 10 letters or digits.";
      if (!/^[A-Za-z0-9]{1,16}$/.test(W.short_name.trim())) return "Member short name must be 1 to 16 letters or digits.";
    }
    return dateProblem();
  }
  function prefixList() { return W.nb.prefixes.split(/[,\s]+/).map(function (p) { return p.trim().toUpperCase(); }).filter(Boolean); }

  function entryProblems(kind) {
    var list = W.files[kind], bad = null;
    list.forEach(function (e) {
      if (bad) return;
      if (e.status === "loading") bad = "Still checking " + e.file.name + ".";
      else if (e.status === "failed") bad = "Could not check " + e.file.name + ". Remove it and add it again.";
      else if (e.res.status === "errors") bad = "Fix or remove " + e.file.name + ".";
    });
    return bad;
  }
  function baseDateProblem() {
    var p = W.files.previous[0];
    if (p && p.res && p.res.meta && p.res.meta.date_reported && W.date && p.res.meta.date_reported >= W.date)
      return "The last CIBIL file is dated " + CF.fmtDate(p.res.meta.date_reported) + ", which is not before the reporting date " + CF.fmtDate(W.date) + ". Is it the right file?";
    return null;
  }
  function step3Problem() {
    var kinds = kindsNeeded();
    for (var i = 0; i < kinds.length; i++) {
      var k = kinds[i];
      if (!W.files[k].length) return "Add the " + KIND_INFO[k].title.toLowerCase() + ".";
      var bp = entryProblems(k);
      if (bp) return bp;
    }
    var bd = baseDateProblem();
    if (bd) return bd;
    if (W.goal === "regular" && isOther() && !(W.picked && W.picked.length)) return "Tick the loan-number prefix to report for.";
    return null;
  }
  function currentProblem() { return W.step === 2 ? step2Problem() : W.step === 3 ? step3Problem() : null; }

  // ------------------------------------------------------------ inspect
  // the server refuses a request over the limit; say so here instead of uploading for minutes first.
  // CF.maxUploadMb is null when the server has no limit (MAX_UPLOAD_MB=0) -> never refused here.
  function tooBig(files) {
    var lim = CF.maxUploadMb, tot = files.reduce(function (n, f) { return n + (f.size || 0); }, 0);
    if (!lim || tot <= lim * 1048576) return null;
    return new CF.ApiError(413, { detail: "The files are " + CF.fmtSize(tot) + " together; the upload limit is " + lim + " MB." });
  }
  async function inspectEntry(kind, entry) {
    var big = tooBig([entry.file]);
    if (big) { entry.status = "failed"; entry.error = big.message; if (root && root.isConnected) { refreshKind(kind); refreshBar(); } return; }
    var fd = new FormData();
    fd.append("kind", kind);
    fd.append("brand", knownBrandKey());
    // Other / new brand: send its loan-number prefixes when known, so other products' rows are skipped while reading
    var pf = !isOther() || kind === "previous" ? [] : (W.goal === "first" ? prefixList() : (W.picked || []));
    if (pf.length) fd.append("prefixes", pf.join(","));
    fd.append("file", entry.file, entry.file.name);
    try {
      entry.res = await CF.api("/api/files/inspect", { method: "POST", form: fd });
      entry.status = "done";
      if (kind === "previous" && entry.res.detected_brand && W.picked === null) W.picked = (entry.res.detected_brand.prefixes || []).slice();
    } catch (e) {
      entry.status = "failed"; entry.error = e.message;
    }
    if (root && root.isConnected) { refreshKind(kind); refreshBar(); }
  }
  function addFiles(kind, fileList) {
    var files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return;
    var info = KIND_INFO[kind];
    if (!info.multi) {
      files = files.slice(0, 1);
      W.files[kind] = []; W.picked = null;
    }
    files.forEach(function (f) {
      var list = W.files[kind];
      if (list.some(function (e) { return e.file.name === f.name && e.file.size === f.size; })) { CF.toast(f.name + " is already added."); return; }
      if (list.length >= MAX_PER_KIND) { CF.toast("At most " + MAX_PER_KIND + " files per box."); return; }
      var entry = { id: ++uid, file: f, status: "loading", res: null, error: null };
      list.push(entry);
      inspectEntry(kind, entry);
    });
    refreshKind(kind); refreshBar();
  }
  function removeFile(kind, entry) {
    W.files[kind] = W.files[kind].filter(function (e) { return e !== entry; });
    if (kind === "previous") W.picked = null;
    refreshKind(kind); refreshBar();
  }

  // ------------------------------------------------------------ rendering
  var kindBoxes = {};
  function stepper() {
    var names = [["What to make", ""], ["Brand and date", ""], ["Upload files", ""], ["Make the file", ""]];
    return h("ol", { class: "stepper", style: null, "aria-label": "Steps" }, names.map(function (n, i) {
      var num = i + 1, cls = "step" + (num < W.step ? " done" : num === W.step ? " on" : "");
      var el = h("li", { class: cls, "aria-current": num === W.step ? "step" : null },
        h("span", { class: "n", text: num < W.step ? "✓" : String(num) }), h("div", { text: n[0] }));
      if (num < W.step && !W.generating) { el.setAttribute("tabindex", "0"); el.setAttribute("role", "button"); el.addEventListener("click", function () { go(num); });
        el.addEventListener("keydown", function (ev) { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(num); } }); }
      return el;
    }));
  }
  function go(n) { W.step = n; draw(); }

  var bar, barMsg, backBtn, nextBtn;
  function actionBar() {
    barMsg = h("span", { class: "muted", id: "wiz-msg" });
    backBtn = h("button", { type: "button", class: "btn", text: "Back", onclick: function () { go(W.step - 1); } });
    nextBtn = h("button", { type: "button", class: "btn primary", onclick: function () { if (!nextBtn.disabled) go(W.step + 1); } }, "Next");
    bar = h("div", { class: "actionbar" }, h("div", { class: "row" }, backBtn, barMsg), nextBtn);
    return bar;
  }
  function refreshBar() {
    if (!bar || !bar.isConnected) return;
    var p = currentProblem();
    backBtn.disabled = W.step === 1 || W.generating;
    nextBtn.disabled = !!p;
    nextBtn.classList.toggle("hide", W.step === 1 || W.step === 4);
    barMsg.textContent = p || "";
    if (W.step === 1) bar.classList.add("hide"); else bar.classList.remove("hide");
  }

  function draw() {
    CF.clear(root);
    kindBoxes = {};
    root.appendChild(h("div", { class: "pagehead" }, h("div", null, h("h1", { text: "New file" }),
      h("p", { text: "Make the file for CIBIL. We check every file you add before making it." })),
      W.step > 1 && !W.generating ? h("button", { type: "button", class: "btn sm", text: "Start over", onclick: function () { W = fresh(); draw(); } }) : null));
    root.appendChild(stepper());
    var body = h("div");
    root.appendChild(body);
    if (W.step === 1) drawStep1(body);
    else if (W.step === 2) drawStep2(body);
    else if (W.step === 3) drawStep3(body);
    else drawStep4(body);
    root.appendChild(actionBar());
    refreshBar();
    var f = root.querySelector("h2"); if (f) { f.setAttribute("tabindex", "-1"); }
  }

  // ---- step 1
  function drawStep1(body) {
    body.appendChild(h("h2", { class: "mb3", text: "What do you want to make?" }));
    function choice(goal, title, text) {
      return h("button", { type: "button", class: "opt big" + (W.goal === goal ? " sel" : ""), "aria-pressed": W.goal === goal ? "true" : "false",
        onclick: function () {
          if (W.goal !== goal) { var keep = W.date; W = fresh(); W.date = keep || (cycleInfo ? cycleInfo.default_date : ""); W.goal = goal; }
          W.step = 2; draw();
        } }, h("b", { text: title }), h("span", { text: text }));
    }
    body.appendChild(h("div", { class: "optgrid2" },
      choice("regular", "Weekly or month-end file", "W1 (9th), W2 (16th), W3 (23rd) or month end (last day). You need the last CIBIL file, and the disbursal, collection and address exports."),
      choice("first", "First upload (new product)", "This brand was never reported to CIBIL, so there is no last file. You need the disbursal, collection and address exports.")));
  }

  // ---- step 2
  function drawStep2(body) {
    body.appendChild(h("h2", { class: "mb3", text: W.goal === "first" ? "Brand and CIBIL details" : "Which brand, and which date?" }));
    var card = h("div", { class: "card pad" });
    body.appendChild(card);

    card.appendChild(h("label", { class: "f", text: "Brand" }));
    var grid = h("div", { class: "brandgrid", role: "group", "aria-label": "Brand" });
    (brandsCache || []).forEach(function (b) {
      var label = b.key === "_other" ? (W.goal === "first" ? "A new brand" : "Other payday brand") : b.label;
      var sub = b.key === "_other" ? (W.goal === "first" ? "Not in this list yet" : "Details are read from the last CIBIL file") : b.product_type;
      grid.appendChild(h("button", { type: "button", class: "opt" + (W.brand === b.key ? " sel" : ""), "aria-pressed": W.brand === b.key ? "true" : "false",
        onclick: function () {
          if (W.brand !== b.key) { clearFiles(); W.brand = b.key; }
          draw();
        } }, h("b", { text: label }), h("span", { class: "muted small", text: sub })));
    });
    card.appendChild(grid);

    if (W.goal === "first" && isOther()) {
      card.appendChild(h("div", { class: "brandbox" },
        field("Brand name", "nb-name", W.nb.name, function (v) { W.nb.name = v; }, "For example Quick Cash"),
        field("Loan-number prefix", "nb-prefix", W.nb.prefixes, function (v) { W.nb.prefixes = v; }, "Letters at the start of the loan numbers, for example ABC. Separate several with commas."),
        field("Code at the end of the file name (optional)", "nb-suffix", W.nb.suffix, function (v) { W.nb.suffix = v; },
          "Like LR in Consumer_ME_30112026_NB37940001_LR.xlsx. Leave blank to use the loan-number prefix."),
        h("div", { class: "hint", text: "Once the file is made, this brand is added to the product list by itself." })));
    }
    if (W.goal === "regular" && isOther()) {
      card.appendChild(h("div", { class: "ok-box mt3", text: "The brand name and loan-number prefix will be read from the last CIBIL file when you add it in the next step. Once the file is made, the brand is added to the product list by itself, so next time just pick it." }));
    }
    if (W.goal === "first") {
      card.appendChild(h("div", { class: "grid2 mt4" },
        field("CIBIL member ID", "mid", W.member_id, function (v) { W.member_id = v; }, "Exactly 10 letters or digits, as given by CIBIL, for example NB12340001", 10),
        field("Member short name", "sname", W.short_name, function (v) { W.short_name = v; }, "1 to 16 letters or digits, as given by CIBIL", 16)));
    }

    var cycleNote = h("div", { class: "mt2", id: "cycle-note" });
    var dateIn = h("input", { class: "in", type: "date", id: "rdate", value: W.date, max: cycleInfo ? cycleInfo.max_date : null,
      "aria-describedby": "cycle-note",
      oninput: function () { W.date = dateIn.value; showCycle(cycleNote); refreshBar(); } });
    card.appendChild(h("div", { class: "field mt4" }, h("label", { class: "f", for: "rdate", text: "Reporting date" }), dateIn, cycleNote,
      h("div", { class: "hint", text: "The date the file is as of. Must be before today." })));
    showCycle(cycleNote);
    if (W.goal === "first") body.appendChild(h("p", { class: "muted mt3", text: "First upload: every loan in the disbursal export up to this date goes into the file, open and closed." }));
  }
  function showCycle(el) {
    CF.clear(el);
    if (!W.date) return;
    var c = CF.cycleOf(W.date);
    if (c) el.appendChild(h("span", null, CF.pill("ok", "Cycle " + c + ": " + CF.CYCLE_TEXT[c])));
    else el.appendChild(h("div", { class: "banner b-warn", role: "alert" }, h("div", { class: "grow", text: "This is not a cycle date. Files are made for the 9th, 16th, 23rd or the last day of the month only." })));
  }
  function field(label, id, val, onset, hint, maxlen) {
    var inp = h("input", { class: "in", type: "text", id: id, value: val, maxlength: maxlen || 60, autocomplete: "off",
      oninput: function () { onset(inp.value); refreshBar(); } });
    return h("div", { class: "field" }, h("label", { class: "f", for: id, text: label }), inp, hint ? h("div", { class: "hint", text: hint }) : null);
  }
  function clearFiles() { W.files = { previous: [], disbursal: [], collections: [], addresses: [] }; W.picked = null; }

  // ---- step 3
  function drawStep3(body) {
    body.appendChild(h("h2", { text: "Upload the files" }));
    body.appendChild(h("p", { class: "muted mb3", text: "Drop files into the boxes or click a box to choose. Each file is checked straight away. A file with a problem must be fixed or removed." }));
    var kinds = kindsNeeded();
    var grid = h("div", { class: "grid2" });
    kinds.forEach(function (k) { grid.appendChild(kindBox(k)); });
    body.appendChild(grid);
    kinds.forEach(function (k) { refreshKind(k); });
  }
  function kindBox(kind) {
    var info = KIND_INFO[kind];
    var input = h("input", { type: "file", id: "in-" + kind, accept: ".xlsx,.xls,.csv", multiple: info.multi, "aria-label": "Choose " + info.title.toLowerCase() + " file" + (info.multi ? "s" : ""),
      onchange: function () { addFiles(kind, input.files); input.value = ""; } });
    var zone = h("div", { class: "zone", onclick: function (e) { if (e.target !== input) input.click(); } },
      h("b", { text: info.multi ? "Drop files here or click to choose" : "Drop the file here or click to choose" }),
      h("span", { text: ".xlsx or .csv" }), input);
    ["dragenter", "dragover"].forEach(function (ev) { zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.add("drag"); }); });
    ["dragleave", "drop"].forEach(function (ev) { zone.addEventListener(ev, function (e) { e.preventDefault(); zone.classList.remove("drag"); }); });
    zone.addEventListener("drop", function (e) { addFiles(kind, e.dataTransfer && e.dataTransfer.files); });
    var list = h("div", { "aria-live": "polite" });
    var extra = h("div");
    var box = h("div", { class: "card uk" },
      h("div", { class: "uk-h" }, h("div", null, h("h3", { text: info.title }), h("p", { text: info.help })),
        info.multi ? null : CF.pill("neu", "Exactly 1")), zone, list, extra);
    kindBoxes[kind] = { list: list, extra: extra };
    return box;
  }
  function refreshKind(kind) {
    var kb = kindBoxes[kind];
    if (!kb || !kb.list.isConnected) return;
    CF.clear(kb.list); CF.clear(kb.extra);
    W.files[kind].forEach(function (e) { kb.list.appendChild(fileCard(kind, e)); });
    if (kind === "previous") detectedPanel(kb.extra);
  }
  function fileCard(kind, e) {
    var cls = "file loading", pillEl = h("span", { class: "spin", role: "status", "aria-label": "Checking" });
    var meta = [CF.fmtSize(e.file.size)], msgs = [];
    if (e.status === "failed") {
      cls = "file err"; pillEl = CF.pill("err", "Not checked");
      msgs.push({ level: "ERROR", text: e.error || "Could not check this file." });
    } else if (e.status === "done") {
      var r = e.res;
      cls = "file " + (r.status === "ok" ? "ok" : r.status === "warnings" ? "warn" : "err");
      pillEl = r.status === "ok" ? CF.pill("ok", "OK") : r.status === "warnings" ? CF.pill("warn", "Check") : CF.pill("err", "Problem");
      meta.push(CF.plural(r.rows, "row"));
      if (r.date_range) meta.push(r.date_range.min === r.date_range.max ? "dated " + CF.fmtDate(r.date_range.min) : "dates " + CF.fmtDate(r.date_range.min) + " to " + CF.fmtDate(r.date_range.max));
      if (kind === "previous" && r.meta) {
        if (r.meta.date_reported) meta.push("reported as of " + CF.fmtDate(r.meta.date_reported));
        if (r.meta.member_id) meta.push("member " + r.meta.member_id + (r.meta.short_name ? " (" + r.meta.short_name + ")" : ""));
      }
      r.issues.forEach(function (i) { msgs.push({ level: i.level, text: i.message + (i.loan_count ? " (" + CF.plural(i.loan_count, "loan") + ")" : "") }); });
      if (r.missing_required && r.missing_required.length) msgs.push({ level: "ERROR", text: "We could not find these columns: " + r.missing_required.join(", ") + ". Check this is the right export." });
      var lateMsg = staleMsg(kind, r);
      if (lateMsg) msgs.push({ level: "WARNING", text: lateMsg });
      if (kind === "previous") { var bd = baseDateProblem(); if (bd) msgs.push({ level: "ERROR", text: bd }); }
    }
    var shown = msgs.slice(0, 6), more = msgs.length - shown.length;
    return h("div", { class: cls },
      h("div", { class: "top-row" }, h("div", null, h("div", { class: "fn", text: e.file.name }), h("div", { class: "meta", text: meta.join(" · ") })),
        h("div", { class: "row" }, pillEl, h("button", { type: "button", class: "btn sm", text: "Remove", "aria-label": "Remove " + e.file.name, onclick: function () { removeFile(kind, e); } }))),
      shown.length ? h("ul", null, shown.map(function (m) {
        return h("li", { class: m.level === "ERROR" ? "bold" : null, text: (m.level === "ERROR" ? "Problem: " : m.level === "WARNING" ? "Check: " : "") + m.text });
      }), more > 0 ? h("li", { class: "muted", text: "and " + more + " more" }) : null) : null);
  }
  function staleMsg(kind, r) {
    if (!r.date_range || !W.date || (kind !== "disbursal" && kind !== "collections")) return null;
    var max = r.date_range.max;
    if (max < W.date) {
      var days = Math.round((CF.parseISO(W.date) - CF.parseISO(max)) / 86400000);
      return "The latest date in this file is " + CF.fmtDate(max) + ", " + CF.plural(days, "day") + " before the reporting date. It may be out of date.";
    }
    return null;
  }
  function detectedPanel(el) {
    if (W.goal !== "regular" || !isOther()) return;
    var p = W.files.previous[0];
    if (!p || p.status !== "done") return;
    var d = p.res.detected_brand;
    if (!d) { el.appendChild(h("div", { class: "err-box", text: "Could not read brand details from this file." })); return; }
    if (!d.prefixes.length) { el.appendChild(h("div", { class: "err-box", text: "This file has no payday loans, so we cannot work out the brand. Check it is the right file." })); return; }
    var box = h("div", { class: "brandbox" }, h("b", { text: "Brand found in this file: " + d.label }));
    if (d.known_brand) box.appendChild(h("div", { class: "small mt1", text: "This looks like " + d.known_brand + ". You can go back and pick that brand instead." }));
    if (d.prefixes.length === 1) {
      box.appendChild(h("div", { class: "mt2", text: "Loan numbers start with " + d.prefixes[0] + " (" + CF.plural(d.rows[d.prefixes[0]] || 0, "loan") + ")." }));
      W.picked = d.prefixes.slice();
    } else {
      box.appendChild(h("div", { class: "mt2", text: "This file has more than one loan-number prefix. Tick the ones to include:" }));
      d.prefixes.forEach(function (px) {
        var cb = h("input", { type: "checkbox", id: "px-" + px, checked: (W.picked || []).indexOf(px) >= 0,
          onchange: function () {
            var s = (W.picked || []).filter(function (x) { return x !== px; });
            if (cb.checked) s.push(px);
            W.picked = s; refreshBar();
          } });
        box.appendChild(h("label", { class: "chk-line mt1", for: "px-" + px }, cb, h("span", { text: px + " (" + CF.plural(d.rows[px] || 0, "loan") + ")" })));
      });
    }
    var sk = Object.keys(d.skipped || {});
    if (sk.length) box.appendChild(h("div", { class: "small muted mt2", text: "Not included (not payday loans): " + sk.map(function (k) { return k + " (" + CF.plural(d.skipped[k].rows, "row") + ")"; }).join(", ") + "." }));
    el.appendChild(box);
  }

  // ---- step 4
  function drawStep4(body) {
    body.appendChild(h("h2", { class: "mb3", text: "Check and make the file" }));
    var d = h("dl", { class: "kv" });
    function kv(k, v) { d.appendChild(h("dt", { text: k })); d.appendChild(h("dd", null, v)); }
    var brandTxt = brandLabel(W.brand);
    if (isOther() && W.goal === "first") brandTxt = W.nb.name.trim() + " (" + prefixList().join(", ") + ")";
    else if (isOther() && W.files.previous[0] && W.files.previous[0].res && W.files.previous[0].res.detected_brand) brandTxt = W.files.previous[0].res.detected_brand.label;
    kv("Making", W.goal === "first" ? "First upload (new product)" : "Weekly or month-end file");
    kv("Brand", brandTxt);
    kv("Reporting date", CF.fmtDate(W.date) + " (cycle " + CF.cycleOf(W.date) + ")");
    if (W.goal === "first") kv("CIBIL member", W.member_id.trim().toUpperCase() + " / " + W.short_name.trim().toUpperCase());
    kindsNeeded().forEach(function (k) {
      var n = W.files[k].length, rows = W.files[k].reduce(function (a, e) { return a + (e.res ? e.res.rows : 0); }, 0);
      kv(KIND_INFO[k].title, CF.plural(n, "file") + ", " + CF.plural(rows, "row"));
    });
    body.appendChild(h("div", { class: "card pad" }, d));
    var warns = [];
    kindsNeeded().forEach(function (k) { W.files[k].forEach(function (e) { if (e.res && e.res.status === "warnings") warns.push(e.file.name); }); });
    if (warns.length) body.appendChild(h("div", { class: "banner b-warn mt3" }, h("div", { class: "grow", text: "Some files have notes (" + warns.join(", ") + "). You can still make the file. Read the notes on the previous step if unsure." })));

    var det = h("details", { class: "card pad mt3" }, h("summary", { class: "bold", text: "Test run with a few loans (optional)" }),
      h("p", { class: "muted small", text: "To only try the tool, type a few loan numbers. The file will contain only those loans and can never be marked as uploaded." }));
    var sample = h("input", { class: "in", type: "text", placeholder: "Loan numbers separated by commas", "aria-label": "Test loan numbers", value: W.sample,
      oninput: function () { W.sample = sample.value; } });
    det.appendChild(sample);
    body.appendChild(det);

    var out = h("div", { class: "mt4", "aria-live": "polite" });
    body.appendChild(out);
    drawGenerateArea(out);
  }

  function drawGenerateArea(out) {
    CF.clear(out);
    if (W.error) out.appendChild(errorBox(W.error));
    if (W.generating) {
      var el = h("div", { class: "card prog" }, h("div", { class: "spin" }), h("div", { class: "elapsed mt2" }),
        h("p", { class: "muted", text: "Making your file. This can take up to a minute. Please keep this page open." }),
        h("div", { class: "bar" }, h("div")));
      out.appendChild(el);
      var t = el.querySelector(".elapsed"), fill = el.querySelector(".bar > div");
      var tick = function () {
        if (!el.isConnected) { clearInterval(iv); return; }
        var s = Math.floor((Date.now() - W.t0) / 1000);
        t.textContent = s + " second" + (s === 1 ? "" : "s");
        fill.style.width = Math.min(95, s * 100 / 60) + "%";
      };
      var iv = setInterval(tick, 500); tick();
      return;
    }
    out.appendChild(h("div", { class: "big-act" },
      h("button", { type: "button", class: "btn primary lg", text: "Make the file", onclick: function () { generate(out); } }),
      h("span", { class: "muted", text: "Nothing is stored except the run record (names, counts, dates)." })));
  }
  function errorBox(e) {
    var box = h("div", { class: "err-box", role: "alert" }, h("b", { text: e.message }));
    var items = [];
    (e.blockers || []).forEach(function (b) { items.push(b.message); });
    if (!items.length) (e.checks || []).forEach(function (c) { if (c.level === "ERROR") items.push(c.text); });
    Object.keys(e.files || {}).forEach(function (k) {
      (e.files[k] || []).forEach(function (i) { if (i.level === "ERROR") items.push((KIND_INFO[k] ? KIND_INFO[k].title : k) + ": " + i.message); });
    });
    if (items.length) box.appendChild(h("ul", null, items.map(function (t) { return h("li", { text: t }); })));
    if (e.errorId) box.appendChild(h("div", { class: "small mt2", text: "Error id: " + e.errorId + ". Quote this to the analyst." }));
    if (e.status === 413) box.appendChild(h("div", { class: "small mt2", text: "Try fewer or smaller files." }));
    return box;
  }

  async function generate(out) {
    var fd = new FormData(), first = W.goal === "first";
    fd.append("brand", W.brand);
    fd.append("report_date", W.date);
    fd.append("cycle", CF.cycleOf(W.date));
    fd.append("first_upload", first ? "true" : "false");
    if (first) {
      fd.append("member_id", W.member_id.trim());
      fd.append("short_name", W.short_name.trim());
      if (isOther()) {
        fd.append("prefixes", prefixList().join(",")); fd.append("brand_name", W.nb.name.trim()); fd.append("suffix", W.nb.suffix.trim());
      }
    } else if (isOther()) {
      fd.append("prefixes", (W.picked || []).join(","));
    }
    if (W.sample.trim()) fd.append("sample_loans", W.sample.trim());
    kindsNeeded().forEach(function (k) {
      W.files[k].forEach(function (e) { fd.append(k, e.file, e.file.name); });
    });
    var big = tooBig(kindsNeeded().reduce(function (n, k) { return n.concat(W.files[k]); }, []).map(function (e) { return e.file; }));
    if (big) { W.error = big; if (root && root.isConnected) { drawGenerateArea(out); refreshBar(); } return; }
    W.error = null; W.generating = true; W.t0 = Date.now();
    if (root && root.isConnected) { drawGenerateArea(out); refreshBar(); var st = root.querySelector(".stepper"); }
    var wiz = W;
    try {
      var data = await CF.api("/api/runs", { method: "POST", form: fd });
      CF.result = { data: data, built: null };
      if (data.product_added) { brandsCache = null; CF.toast("Added to the product list: " + data.product_added); }
      CF.wizardReset();
      location.hash = "#/review";
    } catch (e) {
      wiz.generating = false; wiz.error = e;
      if (W === wiz && root && root.isConnected && out.isConnected) { drawGenerateArea(out); refreshBar(); }
    }
  }

  // ------------------------------------------------------------ route
  async function render(main, route, alive) {
    if (!dragGuard) {     // dropping a file outside a box must not make the browser open it
      dragGuard = true;
      ["dragover", "drop"].forEach(function (ev) { window.addEventListener(ev, function (e) { if (!e.target.closest || !e.target.closest(".zone")) e.preventDefault(); }); });
    }
    if (!W) W = fresh();
    if (!brandsCache || CF.brandsChanged) {
      var bj = await CF.api("/api/brands");
      brandsCache = bj.brands; CF.maxUploadMb = bj.max_upload_mb > 0 ? bj.max_upload_mb : null; CF.brandsChanged = false;
    }
    if (!cycleInfo) cycleInfo = await CF.api("/api/cycle-info");
    if (!alive()) return;
    var p = route.params;
    if (p.brand || p.date) {      // prefilled from Home
      if (!W.generating) {
        W = fresh(); W.goal = "regular";
        if ((brandsCache || []).some(function (b) { return b.key === p.brand; })) { W.brand = p.brand; W.step = 2; }
        W.date = /^\d{4}-\d{2}-\d{2}$/.test(p.date || "") ? p.date : "";
      }
      history.replaceState(null, "", "#/new");
    }
    if (!W.date && W.goal) W.date = cycleInfo.default_date;
    root = main;
    draw();
  }

  CF.routes.new = { title: "New file", render: render };
})();
