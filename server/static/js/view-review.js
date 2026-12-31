/* Review screen for a run that was just made: blockers, needs attention, numbers, downloads, for information. */
(function () {
  "use strict";
  var CF = window.CF, h = CF.h;

  var GROUP_TITLES = {
    "2": ["Closed in the disbursal sheet, but the closing payment is after the reporting date", "These are shown as open in the file."],
    "3": ["Not in the disbursal export, status taken from collections", "Their open/closed status comes from the collection export."],
    "4": ["Penalty-only cases", "Only a penalty is outstanding."],
    "5": ["Missing from the last CIBIL file, added now", "These loans should have been in an earlier file and are in this one."],
    "6": ["Collections show closed but the disbursal sheet says open", "These are shown as open, as the disbursal sheet says."]
  };                                       // group 7 (other notes) is not shown on screen; it stays in the checklist file
  var SKIP_WARN = { pan_conflicts: 1, left_out: 1, not_in_disbursal: 1 };

  function subTable(t, groupPrefix) {
    var gi = t.columns.indexOf("Group");
    if (gi < 0) return { columns: [], rows: [], total: 0 };
    var cols = t.columns.filter(function (c, i) { return i !== gi; });
    var rows = t.rows.filter(function (r) { return String(r[gi]).indexOf(groupPrefix) === 0; })
      .map(function (r) { return r.filter(function (v, i) { return i !== gi; }); });
    return { columns: cols, rows: rows, total: rows.length };
  }
  function groupsOf(t) {
    var gi = t.columns.indexOf("Group"), seen = {};
    if (gi < 0) return [];
    t.rows.forEach(function (r) { var m = /^(\d+[a-z]?)\./.exec(String(r[gi])); if (m) seen[m[1]] = 1; });
    return Object.keys(seen);
  }

  function card(o) {
    var body = h("div", { class: "abody" });
    var built = false;
    var head = h("button", { type: "button", class: "ahead", "aria-expanded": "false" },
      h("span", { class: "big", text: CF.inr(o.big) }),
      h("span", { class: "txt" }, h("b", { text: o.title }), h("span", { text: o.text || "" })),
      h("span", { class: "chev", "aria-hidden": "true" }));
    var el = h("div", { class: "card acard sev-" + (o.sev || "neu") }, head, body);
    head.addEventListener("click", function () {
      var open = !el.classList.contains("open");
      el.classList.toggle("open", open);
      head.setAttribute("aria-expanded", open ? "true" : "false");
      if (open && !built) {
        built = true;
        if (o.todo) body.appendChild(h("div", { class: "todo" }, h("b", { text: "What to do:" }), o.todo));
        if (o.table && o.table.rows.length) body.appendChild(CF.dataTable(o.table));
        else body.appendChild(h("div", { class: "empty", text: "No rows to show." }));
      }
    });
    return el;
  }

  function fileLink(f, label, primary, disabled) {
    if (disabled) return h("span", { class: "btn lg primary dis", "aria-disabled": "true", text: label });
    f.url = f.url || CF.saveBlob(f);
    return h("a", { class: "btn" + (primary ? " primary lg" : ""), href: f.url, download: f.name, text: label });
  }

  function section(title, count) {
    return h("div", { class: "sec" }, h("h2", { text: title }), count !== undefined ? h("span", { class: "count", text: count }) : null);
  }

  function render(main) {
    var res = CF.result;
    if (!res) {
      main.appendChild(h("div", { class: "card empty" }, h("b", { text: "No file to review here" }),
        h("p", null, "Files are not kept on the server. Make a new file, or open an earlier run from History to see its details."),
        h("div", { class: "row", style: null }, h("a", { class: "btn primary", href: "#/new", text: "Make a file" }), h("a", { class: "btn", href: "#/history", text: "History" }))));
      return;
    }
    var d = res.data, run = d.run, T = d.tables, S = d.summary || {}, files = d.files;
    var blocked = d.blockers.length > 0;
    var head = h("div", { class: "pagehead" });
    var statusHolder = h("span");
    var sub = h("p");
    var draw = function () {
      CF.clear(statusHolder);
      statusHolder.appendChild(CF.statusPill(run.status));
      if (run.is_test) statusHolder.appendChild(h("span", { class: "mt1" }, " ", CF.pill("blk", "Test run")));
      CF.clear(sub);
      sub.appendChild(document.createTextNode(CF.CYCLE_TEXT[run.cycle] + " · as of " + CF.fmtDate(run.report_date) + " · run #" + run.id + " · made by " + (run.created_by.name || "?") + " · " + files.cibil.name));
    };
    draw();
    head.appendChild(h("div", null, h("h1", { text: run.brand_label }), sub));
    head.appendChild(statusHolder);
    main.appendChild(head);

    // 1. blockers
    if (blocked) {
      main.appendChild(h("div", { class: "blockers", role: "alert" }, h("h3", { text: "Do not upload this file to CIBIL" }),
        h("ul", null, d.blockers.map(function (b) { return h("li", { text: b.message }); })),
        d.spec.failed > 0 ? h("p", { class: "small", text: "Download the list of format failures below to see which loans and fields need fixing, then make the file again." }) : null));
    }

    // 2. needs attention
    var att = [], info = [];
    // collection-data guards (Anuj 2026-12-31) - the ones that can wrongly show a customer as a defaulter go first
    var g11 = subTable(T.checklist, "11."), n11 = S.check_payment || g11.total;
    if (n11) att.push(card({ sev: "warn", big: n11, title: CF.plural(n11, "loan") + " shown OPEN and overdue, but the disbursal sheet says closed",
      text: "The collection export has no closing payment for them, so they go to CIBIL as unpaid (overdue \u20b9" + CF.inr(S.check_payment_overdue || 0) + " in total). If these customers paid, the payment is missing from the collection export.",
      todo: " Check these payments before uploading. If they were paid, fix the collection export and make the file again.", table: g11 }));
    var g10 = subTable(T.checklist, "10."), n10 = S.writeoff_conflicts || g10.total;
    if (n10) att.push(card({ sev: "warn", big: n10, title: CF.plural(n10, "write-off") + " only in the collections - NOT reported as written off",
      text: "The collection export books a write-off, but the disbursal sheet does not say Write Off, so these are reported as normal loans.",
      todo: " Confirm in CRM. If they are written off, update the disbursal sheet and make the file again.", table: g10 }));
    var missedN = T.missed.total;
    if (missedN) att.push(card({ sev: "warn", big: missedN, title: CF.plural(missedN, "loan") + " not in the last CIBIL file (missed)",
      text: "Open in the disbursal export, but they were not in the last CIBIL file.",
      todo: " Check the \"Reported as\" column to see how each loan is shown in this file.", table: T.missed }));
    var qn = S.queries || T.queries.total;
    if (qn) att.push(card({ sev: "warn", big: qn, title: "Customers paid us but we have no loan data — they are NOT in the file",
      text: CF.plural(qn, "customer") + ", payments received in this period.",
      todo: " Send the queries file to CRM. Once CRM has the loan data, they can go in the next file.", table: T.queries }));
    var pan = subTable(T.checklist, "9.");
    var panN = S.pan_conflicts || pan.total;
    if (panN) att.push(card({ sev: "warn", big: panN, title: CF.plural(panN, "loan") + " with a different PAN",
      text: "The PAN in the last CIBIL file is not the same as in the disbursal export. The last file's PAN is kept.",
      todo: " Check the right PAN in CRM.", table: pan }));
    var left = subTable(T.checklist, "1.");
    var leftN = S.left_out || left.total;
    if (leftN) att.push(card({ sev: "warn", big: leftN, title: CF.plural(leftN, "loan") + " left out for missing data",
      text: "Some details (address, date of birth, PAN and so on) are missing, so these loans are not in the file.",
      todo: " Send this list to CRM to fix. They go in the next cycle once fixed.", table: left }));
    var ign = T.ignored_closed;
    if (ign.total) att.push(card({ sev: "warn", big: ign.total, title: CF.plural(ign.total, "closed loan") + " left out",
      text: "Not in the last CIBIL file and already closed by the reporting date (or the collections do not show when they closed) — left out.",
      todo: " Confirm they are closed.", table: ign }));

    var g12 = subTable(T.checklist, "12."), n12 = S.duplicate_payments || g12.total;
    if (n12) att.push(card({ sev: "warn", big: n12, title: CF.plural(n12, "loan") + " with the same payment entered more than once",
      text: "Same loan, date, amount and status more than once in the collection export. Every copy is counted as paid.",
      todo: " Check they are not double entries. If they are, fix the collection export and make the file again.", table: g12 }));
    var g13 = subTable(T.checklist, "13."), n13 = S.suspicious_payments || g13.total;
    if (n13) att.push(card({ sev: "warn", big: n13, title: CF.plural(n13, "loan") + " with a suspicious payment",
      text: "A payment dated before the loan was disbursed, or more than 1.5x what was due.",
      todo: " Check the amount, date and loan number in the collection export.", table: g13 }));

    var warnList = d.warnings.filter(function (w) { return !SKIP_WARN[w.code] && w.level !== "INFO"; });

    main.appendChild(section("Needs attention", att.length || warnList.length ? CF.inr(att.length + warnList.length) : ""));
    if (!att.length && !warnList.length) main.appendChild(h("div", { class: "banner b-ok" }, h("div", { class: "grow", text: "Nothing needs your attention." })));
    if (warnList.length) main.appendChild(h("div", { class: "banner b-warn" }, h("div", { class: "grow" }, warnList.map(function (w) { return h("div", { text: w.message }); }))));
    att.forEach(function (c) { main.appendChild(c); });

    // 3. for information
    if (T.written_off.total) info.push(card({ sev: "neu", big: T.written_off.total, title: CF.plural(T.written_off.total, "write-off"), text: "Loans reported as written off.", table: T.written_off }));
    if (T.settled.total) info.push(card({ sev: "neu", big: T.settled.total, title: CF.plural(T.settled.total, "settlement"), text: "Loans reported as settled.", table: T.settled }));
    groupsOf(T.checklist).forEach(function (g) {
      var t = GROUP_TITLES[g]; if (!t) return;
      var sub2 = subTable(T.checklist, g + ".");
      info.push(card({ sev: "neu", big: sub2.total, title: t[0], text: t[1], table: sub2 }));
    });
    // no "Other notes" list (Anuj 2026-12-09): engine/input/info notes are not shown on screen
    // "For information" goes at the very end of the page (Anuj 2026-12-09), built here, added after Downloads
    var infoBlock = [section("For information", info.length ? CF.inr(info.length) : "")].concat(info);
    if (!info.length) infoBlock.push(h("p", { class: "muted", text: "Nothing else to report." }));

    // format failures: one small line when clean
    var fmtOut = d.spec.removed_loans || 0;
    if (d.spec.failed > 0) main.appendChild(h("div", { class: "err-box" }, h("b", { text: CF.plural(d.spec.failed, "format check") + " failed. " }), "The file does not follow CIBIL's format in these places."));
    else if (fmtOut > 0) main.appendChild(h("div", { class: "warn-box" }, h("b", { text: CF.plural(fmtOut, "loan") + " failed CIBIL's format check and " + (fmtOut === 1 ? "was" : "were") + " left out of the file. " }), "The rest of the file passes every format check and can be downloaded. Download the format failures (csv) to see which field failed, fix those loans in CRM and make the file again."));
    else main.appendChild(h("div", { class: "fmt-ok", text: "No format failures." }));

    // 4. numbers
    main.appendChild(section("Summary"));
    var k = [["Loans in the file", S.rows], ["Open", S.open], ["Closed", S.closed], ["Settled", S.settled], ["Written off", S.written_off],
      ["Carried over from last file", S.carried_forward], ["New loans", S.new_loans], ["Loans overdue", S.overdue_rows]];
    main.appendChild(h("div", { class: "kpis" }, k.map(function (x) {
      return h("div", { class: "kpi" }, h("span", { text: x[0] }), h("b", { text: CF.inr(x[1] || 0) }));
    })));

    // 5. downloads
    main.appendChild(section("Downloads"));
    var dl = h("div", { class: "card pad" });
    var links = h("div", { class: "dl-list" });
    var mark = h("div", { class: "mt4" });
    var drawDl = function () {
      CF.clear(links);
      var uploaded = run.status === "uploaded";
      links.appendChild(fileLink(files.cibil, uploaded ? "Download CIBIL file" : "Download CIBIL file (draft)", true, blocked));
      if (blocked) links.appendChild(h("span", { class: "small", text: "Downloading is switched off because of the problems above." }));
      links.appendChild(h("div", { class: "row wrapr" },
        fileLink(files.checklist, "Download checklist", false),
        files.queries ? fileLink(files.queries, "Download queries for CRM", false) : null,
        files.spec_failures && (d.spec.failed > 0 || (d.spec.removed_loans || 0) > 0) ? fileLink(files.spec_failures, "Download format failures (csv)", false) : null));
      links.appendChild(h("div", { class: "small muted", text: "File: " + files.cibil.name + " · " + CF.fmtSize(files.cibil.size) + " · file fingerprint " + files.cibil.sha256.slice(0, 12) + "..." }));
    };
    drawDl();
    dl.appendChild(links);
    dl.appendChild(mark);
    main.appendChild(dl);
    drawMark(mark, run, blocked, function (newRun) { run = newRun; res.data.run = newRun; draw(); drawDl(); drawMark(mark, run, blocked, null); });

    // 6. for information (last)
    infoBlock.forEach(function (n) { main.appendChild(n); });

    main.appendChild(h("div", { class: "row mt5" }, h("a", { class: "btn", href: "#/home", text: "Back to Home" }),
      h("a", { class: "btn", href: "#/new", text: "Make another file", onclick: function () { CF.wizardReset(); } })));
  }

  function drawMark(el, run, blocked, onDone) {
    CF.clear(el);
    if (run.status === "uploaded") {
      el.appendChild(h("div", { class: "ok-box" }, h("b", { text: "Marked as uploaded to CIBIL. " }),
        "By " + ((run.uploaded_by && run.uploaded_by.name) || "?") + " on " + CF.fmtDateTime(run.uploaded_at) + "."));
      return;
    }
    el.appendChild(h("h3", { text: "Mark as uploaded to CIBIL" }));
    if (run.is_test) { el.appendChild(h("p", { class: "muted", text: "This is a test run (sample loans). A test run can never be marked as uploaded." })); return; }
    if (blocked) { el.appendChild(h("p", { class: "muted", text: "This file has problems, so it cannot be marked as uploaded." })); return; }
    el.appendChild(h("p", { class: "muted", text: "Click this after you have uploaded the file to CIBIL. Home then shows it as done." }));
    var msg = h("div", { class: "mt2", "aria-live": "polite" });
    var btn = h("button", { type: "button", class: "btn primary", text: "Mark as uploaded to CIBIL", onclick: send });
    el.appendChild(btn); el.appendChild(msg);
    async function send() {
      btn.disabled = true;
      CF.clear(msg); msg.appendChild(h("span", { class: "spin" }));
      try {
        var nr = await CF.api("/api/runs/" + run.id + "/mark-uploaded", { method: "POST", form: new FormData() });
        CF.toast("Marked as uploaded.");
        if (onDone) onDone(nr);
      } catch (e) {
        btn.disabled = false;
        CF.clear(msg);
        msg.appendChild(h("div", { class: "err-box", role: "alert", text: e.message || "Could not mark as uploaded." }));
      }
    }
  }

  CF.routes.review = { title: "Review", render: render };
})();
