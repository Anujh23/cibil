/* Home: brand x cycle grid for one month. */
(function () {
  "use strict";
  var CF = window.CF, h = CF.h;

  function cell(c, today) {
    var future = c.report_date >= today;
    var box = h("div", { class: "hcell" });
    box.appendChild(h("div", { class: "row" }, CF.statusPill(c.status)));
    box.appendChild(h("div", { class: "d", text: "As of " + CF.fmtDate(c.report_date) }));
    if (c.status === "uploaded") {
      if (c.file) box.appendChild(h("div", { class: "file-nm", text: c.file }));
      box.appendChild(h("div", { class: "d", text: "by " + (c.by || "?") + ", " + CF.fmtDateTime(c.at) }));
    } else {
      var late = c.days_left < 0;
      box.appendChild(h("div", { class: "dd" + (late ? " late" : ""),
        text: late ? "Due " + CF.fmtDate(c.due_date) + " (" + CF.plural(-c.days_left, "day") + " late)"
          : "Due " + CF.fmtDate(c.due_date) + (c.days_left <= 7 ? " (" + CF.plural(c.days_left, "day") + " left)" : "") }));
      if (c.status === "draft" && c.at) box.appendChild(h("div", { class: "d", text: "Draft by " + (c.by || "?") + ", " + CF.fmtDateTime(c.at) }));
      if (future) box.appendChild(h("div", { class: "d", text: "Reporting date not reached yet" }));
    }
    if (c.run_id) box.appendChild(h("a", { class: "small", href: "#/run/" + c.run_id, text: "View details" }));
    return box;
  }

  // the cycle to offer first: earliest one on or before yesterday that is not uploaded
  function nextCell(row, today) {
    return row.cycles.filter(function (c) { return c.status !== "uploaded" && c.report_date < today; })[0] || null;
  }

  // "Add product": a new payday brand gets its own row on Home and in the New file list
  function addProductCard() {
    var st = { name: "", prefixes: "", code: "" }, busy = false;
    var err = h("div", { class: "err-box mt2", role: "alert", hidden: true });
    function inp(label, id, key, hint, max) {
      var i = h("input", { class: "in", type: "text", id: id, maxlength: max, autocomplete: "off", oninput: function () { st[key] = i.value; } });
      return h("div", { class: "field" }, h("label", { class: "f", for: id, text: label }), i, h("div", { class: "hint", text: hint }));
    }
    var save = h("button", { type: "submit", class: "btn primary", text: "Add product" });
    var form = h("form", { class: "card mt3 pad", hidden: true, onsubmit: async function (ev) {
      ev.preventDefault();
      if (busy) return;
      busy = true; save.disabled = true; err.hidden = true;
      try {
        var p = await CF.apiPost("/api/products", { name: st.name, prefixes: st.prefixes.toUpperCase(), code: st.code.toUpperCase() });
        CF.brandsChanged = true;
        CF.toast("Added " + p.label + ". It now shows on Home and under New file.");
        CF.render();
      } catch (e) {
        err.textContent = e.message; err.hidden = false; busy = false; save.disabled = false;
      }
    } },
      h("h2", { text: "Add a new payday product" }),
      h("p", { class: "muted small mb3", text: "For a payday brand that is not in the list yet. Nothing about customers is saved, only these three details." }),
      inp("Product name", "np-name", "name", "For example Credit Sure", 60),
      inp("Loan-number prefix", "np-prefix", "prefixes", "The letters every loan number of this product starts with, for example CRS. Separate several with commas.", 40),
      inp("Code at the end of the file name (optional)", "np-code", "code", "Like LR in Consumer_ME_30112026_NB37940001_LR.xlsx. Leave blank to use the prefix.", 10),
      err,
      h("div", { class: "row mt3" }, save,
        h("button", { type: "button", class: "btn", text: "Cancel", onclick: function () { form.hidden = true; open.hidden = false; } })));
    var open = h("button", { type: "button", class: "btn", text: "+ Add product", onclick: function () {
      form.hidden = false; open.hidden = true; form.querySelector("input").focus(); } });
    return h("div", { class: "mt3" }, open, form);
  }

  async function removeProduct(row) {
    if (!window.confirm("Remove " + row.brand_label + " from the product list? Its past files stay in History.")) return;
    try {
      await CF.api("/api/products/" + encodeURIComponent(row.brand_key), { method: "DELETE" });
      CF.brandsChanged = true;
      CF.toast(row.brand_label + " removed.");
      CF.render();
    } catch (e) { CF.toast(e.message); }
  }

  async function render(main, route, alive) {
    var month = route.params.month || "";
    var d = await CF.api("/api/home" + (month ? "?month=" + encodeURIComponent(month) : ""));
    if (!alive()) return;
    var today = d.today;
    var overdue = 0;
    d.rows.forEach(function (r) { r.cycles.forEach(function (c) { if (c.status === "overdue") overdue++; }); });
    var go = function (delta) { location.hash = "#/home?month=" + CF.shiftMonth(d.month, delta); };

    main.appendChild(h("div", { class: "pagehead" },
      h("div", null, h("h1", { text: "Home" }), h("p", { text: "Which bureau files are done and which are due." })),
      h("div", { class: "monthbar" },
        h("button", { type: "button", class: "btn sm", "aria-label": "Previous month", text: "‹ Prev",
          disabled: d.min_month && d.month <= d.min_month ? "disabled" : null, onclick: function () { go(-1); } }),
        h("b", { text: CF.monthLabel(d.month) }),
        h("button", { type: "button", class: "btn sm", "aria-label": "Next month", text: "Next ›", onclick: function () { go(1); } }))));

    if (overdue) {
      main.appendChild(h("div", { class: "banner b-err", role: "status" },
        h("div", { class: "grow" }, h("b", { text: CF.plural(overdue, "file") + " overdue in " + CF.monthLabel(d.month) + ". " }),
          "Upload to CIBIL was due and is not marked done.")));
    }

    var thead = h("tr", null, h("th", { text: "Brand" }),
      ["W1", "W2", "W3", "ME"].map(function (c) { return h("th", { text: CF.CYCLE_TEXT[c] }); }), h("th", { text: "" }));
    var body = h("tbody");
    d.rows.forEach(function (row) {
      var nxt = nextCell(row, today);
      var tr = h("tr", null, h("td", null, h("b", { text: row.brand_label }),
          row.custom && CF.me && CF.me.role === "admin" ? h("div", null, h("button", { type: "button", class: "linkbtn small",
            text: "Remove", "aria-label": "Remove " + row.brand_label, onclick: function () { removeProduct(row); } })) : null),
        row.cycles.map(function (c) { return h("td", null, cell(c, today)); }),
        h("td", { class: "right" }, h("a", {
          class: "btn" + (nxt ? " primary" : ""), text: "Make file",
          href: "#/new?brand=" + encodeURIComponent(row.brand_key) + (nxt ? "&date=" + nxt.report_date : "")
        })));
      body.appendChild(tr);
    });
    if (!d.rows.length) main.appendChild(h("div", { class: "card empty" }, h("b", { text: "No brands set up" })));
    else main.appendChild(h("div", { class: "card tablewrap" }, h("table", { class: "hgrid" }, h("thead", null, thead), body)));
    main.appendChild(addProductCard());
    main.appendChild(h("p", { class: "muted small mt3", text: "A product that was never reported to CIBIL before? Use New file and choose First upload." }));
  }

  CF.routes.home = { title: "Home", render: render };
})();
