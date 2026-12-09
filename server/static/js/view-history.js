/* History list + run detail (metadata only; files are not stored on the server). */
(function () {
  "use strict";
  var CF = window.CF, h = CF.h;
  var KIND_NAME = { previous: "Last CIBIL file", disbursal: "Disbursal export", collections: "Collection export", addresses: "CIBIL data / address report" };

  function sel(id, label, options, value, onchange) {
    var s = h("select", { class: "in", id: id, onchange: function () { onchange(s.value); } },
      options.map(function (o) { return h("option", { value: o[0], selected: o[0] === value, text: o[1] }); }));
    return h("div", { class: "field" }, h("label", { class: "f", for: id, text: label }), s);
  }

  async function list(main, route, alive) {
    var p = route.params, brand = p.brand || "", status = p.status || "", month = p.month || "";
    var qs = [];
    if (brand) qs.push("brand=" + encodeURIComponent(brand));
    if (status) qs.push("status=" + encodeURIComponent(status));
    if (month) qs.push("month=" + encodeURIComponent(month));
    var results = await Promise.all([CF.api("/api/runs" + (qs.length ? "?" + qs.join("&") : "")), CF.api("/api/brands")]);
    if (!alive()) return;
    var runs = results[0].runs, brands = results[1].brands;
    var apply = function (k, v) {
      var np = { brand: brand, status: status, month: month }; np[k] = v;
      var parts = Object.keys(np).filter(function (x) { return np[x]; }).map(function (x) { return x + "=" + encodeURIComponent(np[x]); });
      location.hash = "#/history" + (parts.length ? "?" + parts.join("&") : "");
    };
    main.appendChild(h("div", { class: "pagehead" }, h("div", null, h("h1", { text: "History" }), h("p", { text: "Every file made, newest first." }))));
    var monthIn = h("input", { class: "in", type: "month", id: "f-month", value: month, onchange: function () { apply("month", monthIn.value); } });
    main.appendChild(h("div", { class: "chip-row" },
      sel("f-brand", "Brand", [["", "All brands"]].concat(brands.filter(function (b) { return b.key !== "_other"; }).map(function (b) { return [b.key, b.label]; })), brand, function (v) { apply("brand", v); }),
      sel("f-status", "Status", [["", "All"], ["draft", "Draft"], ["uploaded", "Uploaded"], ["superseded", "Replaced"]], status, function (v) { apply("status", v); }),
      h("div", { class: "field" }, h("label", { class: "f", for: "f-month", text: "Month" }), monthIn),
      (brand || status || month) ? h("a", { class: "btn sm", href: "#/history", text: "Clear filters" }) : null));
    if (!runs.length) {
      main.appendChild(h("div", { class: "card empty" }, h("b", { text: "No runs found" }), "Change the filters, or make a file from New file."));
      return;
    }
    var body = h("tbody");
    runs.forEach(function (r) {
      var go = function () { location.hash = "#/run/" + r.id; };
      body.appendChild(h("tr", { class: "click", onclick: go },
        h("td", null, h("a", { href: "#/run/" + r.id, text: "#" + r.id, onclick: function (e) { e.stopPropagation(); } })),
        h("td", { text: r.brand_label }), h("td", { text: r.cycle }), h("td", { class: "nowrap", text: CF.fmtDate(r.report_date) }),
        h("td", null, CF.statusPill(r.status), r.is_test ? [" ", CF.pill("blk", "Test")] : null),
        h("td", { class: "c-num", text: CF.inr((r.summary || {}).rows || 0) }),
        h("td", { text: (r.created_by.name || "?") + ", " + CF.fmtDateTime(r.created_at) }),
        h("td", { text: r.uploaded_by ? r.uploaded_by.name + ", " + CF.fmtDateTime(r.uploaded_at) : "-" })));
    });
    main.appendChild(h("div", { class: "card tablewrap" }, h("table", { class: "t" },
      h("thead", null, h("tr", null, ["Run", "Brand", "Cycle", "As of", "Status", "Loans", "Made by", "Uploaded by"].map(function (t) { return h("th", { text: t }); }))), body)));
    if (runs.length >= 200) main.appendChild(h("p", { class: "muted small mt2", text: "Showing the latest 200 runs. Use the filters to narrow down." }));
  }

  function kv(k, v) { return [h("dt", { text: k }), h("dd", null, v)]; }

  async function detail(main, route, alive) {
    var r = await CF.api("/api/runs/" + encodeURIComponent(route.arg));
    if (!alive()) return;
    var S = r.summary || {}, sp = r.spec || {};
    main.appendChild(h("div", { class: "pagehead" }, h("div", null, h("a", { href: "#/history", text: "‹ History" }),
      h("h1", { class: "mt1", text: r.brand_label + " · " + CF.CYCLE_TEXT[r.cycle] }), h("p", { text: "As of " + CF.fmtDate(r.report_date) + " · run #" + r.id })),
      h("div", { class: "row" }, CF.statusPill(r.status), r.is_test ? CF.pill("blk", "Test run") : null)));
    if (r.status === "superseded") main.appendChild(h("div", { class: "banner b-neu" }, h("div", { class: "grow", text: "A later upload for the same brand and date replaced this run." })));
    if (r.status === "draft" && !r.is_test) main.appendChild(h("div", { class: "banner b-neu" }, h("div", { class: "grow", text: "Draft files are not stored on the server. To get the file again, make it again from New file." })));
    if (r.status === "draft" && !r.is_test && !r.blockers.length) {      // uploaded to CIBIL later -> mark it here
      var mbtn = h("button", { type: "button", class: "btn primary", text: "Mark as uploaded to CIBIL", onclick: async function () {
        mbtn.disabled = true;
        try {
          await CF.api("/api/runs/" + r.id + "/mark-uploaded", { method: "POST", form: new FormData() });
          CF.toast("Marked as uploaded."); CF.render();
        } catch (e) { mbtn.disabled = false; CF.toast(e.message || "Could not mark as uploaded."); }
      } });
      main.appendChild(h("div", { class: "row mb3" }, mbtn, h("span", { class: "muted small", text: "Click after you have uploaded " + (r.output_name || "this file") + " to CIBIL." })));
    }

    if (r.blockers.length) main.appendChild(h("div", { class: "blockers" }, h("h3", { text: "Problems found" }), h("ul", null, r.blockers.map(function (b) { return h("li", { text: b.message }); }))));
    var rw = r.warnings.filter(function (w) { return w.code !== "not_in_disbursal" && w.level !== "INFO"; });   // notes not shown
    if (rw.length) main.appendChild(h("div", { class: "banner b-warn" }, h("div", { class: "grow" }, rw.map(function (w) { return h("div", { text: w.message }); }))));

    var dl = h("dl", { class: "kv" });
    [["Made by", (r.created_by.name || "?") + ", " + CF.fmtDateTime(r.created_at)],
     ["Uploaded to CIBIL", r.uploaded_by ? r.uploaded_by.name + ", " + CF.fmtDateTime(r.uploaded_at) : "Not marked as uploaded"],
     ["CIBIL file", r.output_name],
     ["File fingerprint", r.output_sha256],
     ["Based on", r.base.sha256 ? r.base.name + (r.base.date ? " (reported " + CF.fmtDate(r.base.date) + ")" : "") : "First upload, no earlier file"],
     ["CIBIL member", r.base.member_id || "-"]].forEach(function (x) { kv(x[0], x[1]).forEach(function (n) { dl.appendChild(n); }); });
    main.appendChild(h("div", { class: "card pad mb4" }, dl));

    main.appendChild(h("div", { class: "sec" }, h("h2", { text: "Numbers" })));
    var k = [["Loans in the file", S.rows], ["Open", S.open], ["Closed", S.closed], ["Settled", S.settled], ["Written off", S.written_off],
      ["Carried over", S.carried_forward], ["New loans", S.new_loans], ["Loans overdue", S.overdue_rows],
      ["Left out (missing data)", S.left_out], ["Closed loans left out", S.ignored_closed], ["Customers with no loan data", S.queries], ["Format failures", sp.failed]];
    main.appendChild(h("div", { class: "kpis" }, k.map(function (x) { return h("div", { class: "kpi" }, h("span", { text: x[0] }), h("b", { text: x[1] === undefined ? "-" : CF.inr(x[1]) })); })));

    main.appendChild(h("div", { class: "sec" }, h("h2", { text: "Files used" })));
    var body = h("tbody");
    (r.inputs || []).forEach(function (i) {
      var range = i.date_min ? (i.date_min === i.date_max ? CF.fmtDate(i.date_min) : CF.fmtDate(i.date_min) + " to " + CF.fmtDate(i.date_max)) : "-";
      body.appendChild(h("tr", null, h("td", { text: KIND_NAME[i.kind] || i.kind }), h("td", { text: i.name }), h("td", { class: "nowrap", text: CF.fmtSize(i.size) }),
        h("td", { class: "c-num", text: i.rows === undefined ? "-" : CF.inr(i.rows) }), h("td", { class: "nowrap", text: range })));
    });
    main.appendChild(h("div", { class: "card tablewrap" }, h("table", { class: "t" },
      h("thead", null, h("tr", null, ["Kind", "File", "Size", "Rows", "Dates covered"].map(function (t) { return h("th", { text: t }); }))), body)));
  }

  CF.routes.history = { title: "History", render: list };
  CF.routes.run = { title: "Run", render: detail };
})();
