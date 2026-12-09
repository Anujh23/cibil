/* Small helpers: DOM builder (no innerHTML, so customer text can never become markup), formatting, dialogs. */
(function () {
  "use strict";
  var CF = window.CF = window.CF || {};
  CF.routes = CF.routes || {};

  // h("div", {class:"x", onclick: fn}, child, "text", [children]) -> element
  function h(tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "class") el.className = v;
        else if (k.slice(0, 2) === "on" && typeof v === "function") el.addEventListener(k.slice(2), v);
        else if (k === "text") el.textContent = v;
        else if (k === "value") el.value = v;
        else if (k === "checked" || k === "disabled" || k === "selected" || k === "multiple") el[k] = !!v;
        else el.setAttribute(k, v === true ? "" : v);
      });
    }
    for (var i = 2; i < arguments.length; i++) add(el, arguments[i]);
    return el;
  }
  function add(el, c) {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) { c.forEach(function (x) { add(el, x); }); return; }
    el.appendChild(c.nodeType ? c : document.createTextNode(String(c)));
  }
  function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); return el; }

  // ---- numbers and dates
  var nf = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });
  function inr(n) { n = Number(n); return isFinite(n) ? nf.format(Math.round(n)) : "0"; }
  function rupees(n) { return "₹" + inr(n); }
  function crore(n) { return "₹" + (Number(n) / 1e7).toFixed(2) + " cr"; }
  function plural(n, one, many) { return inr(n) + " " + (Number(n) === 1 ? one : (many || one + "s")); }
  var MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  function parseISO(s) { var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s || ""); return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null; }
  function fmtDate(s) { var d = parseISO(s); return d ? d.getDate() + " " + MON[d.getMonth()] + " " + d.getFullYear() : (s || "-"); }
  function fmtDateTime(s) {
    if (!s) return "-";
    var d = new Date(s); if (isNaN(d)) return s;
    var hh = d.getHours(), mm = ("0" + d.getMinutes()).slice(-2), ap = hh >= 12 ? "pm" : "am";
    hh = hh % 12 || 12;
    return d.getDate() + " " + MON[d.getMonth()] + " " + d.getFullYear() + ", " + hh + ":" + mm + " " + ap;
  }
  function monthLabel(ym) { var p = (ym || "").split("-"); return MONTHS[+p[1] - 1] + " " + p[0]; }
  function shiftMonth(ym, delta) {
    var p = ym.split("-"), d = new Date(+p[0], +p[1] - 1 + delta, 1);
    return d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2);
  }
  function isoDate(d) { return d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2) + "-" + ("0" + d.getDate()).slice(-2); }
  function cycleOf(iso) {
    var d = parseISO(iso); if (!d) return null;
    var day = d.getDate(), last = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
    if (day === 9) return "W1"; if (day === 16) return "W2"; if (day === 23) return "W3"; if (day === last) return "ME";
    return null;
  }
  var CYCLE_TEXT = { W1: "Weekly (9th)", W2: "Weekly (16th)", W3: "Weekly (23rd)", ME: "Month end" };
  function fmtSize(b) {
    b = Number(b) || 0;
    return b >= 1048576 ? (b / 1048576).toFixed(1) + " MB" : b >= 1024 ? Math.round(b / 1024) + " KB" : b + " bytes";
  }

  // ---- bits of UI
  function pill(kind, text) { return h("span", { class: "pill p-" + kind, text: text }); }
  var STATUS_PILL = {
    not_started: ["neu", "Not started"], draft: ["due", "Draft"], uploaded: ["ok", "Uploaded"],
    overdue: ["err", "Overdue"], superseded: ["neu", "Replaced"]
  };
  function statusPill(s) { var p = STATUS_PILL[s] || ["neu", s]; return pill(p[0], p[1]); }

  var toastTimer;
  function toast(text) {
    var old = document.querySelector(".toast"); if (old) old.remove();
    var t = h("div", { class: "toast", role: "status", text: text });
    document.body.appendChild(t);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.remove(); }, 3500);
  }

  // modal: body = element; buttons = [{label, primary, onclick(close) -> optional Promise}]
  function modal(title, body, buttons) {
    var dlg = h("dialog", null, h("h3", { text: title }), body);
    var close = function () { dlg.close(); dlg.remove(); };
    var bar = h("div", { class: "dlg-actions" });
    buttons.forEach(function (b) {
      bar.appendChild(h("button", {
        type: "button", class: "btn" + (b.primary ? " primary" : ""), text: b.label,
        onclick: function () { if (b.onclick) b.onclick(close, dlg); else close(); }
      }));
    });
    dlg.appendChild(bar);
    dlg.addEventListener("cancel", function () { dlg.remove(); });
    document.body.appendChild(dlg);
    dlg.showModal();
    return { close: close, el: dlg };
  }

  function saveBlob(file) {     // {name, mime, b64} -> Blob URL
    var bin = atob(file.b64), arr = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return URL.createObjectURL(new Blob([arr], { type: file.mime || "application/octet-stream" }));
  }

  // ---- table with client-side search + paging. data = {columns, rows, total, truncated}
  var NUM_COL = /amount|paid|overdue|principal|written|settle/i;
  function dataTable(data, opts) {
    opts = opts || {};
    var size = opts.pageSize || 25, page = 0, q = "";
    var rows = data.rows || [], filtered = rows;
    var wrap = h("div");
    var body = h("tbody"), info = h("span"), prev, next;
    var numCols = data.columns.map(function (c) { return NUM_COL.test(c); });
    function draw() {
      clear(body);
      var from = page * size;
      filtered.slice(from, from + size).forEach(function (r) {
        body.appendChild(h("tr", null, r.map(function (v, i) {
          var txt = v;
          if (numCols[i] && v !== "" && !isNaN(Number(v))) txt = inr(v);
          return h("td", { class: numCols[i] ? "c-num" : "cell", title: numCols[i] ? null : v, text: txt });
        })));
      });
      var to = Math.min(from + size, filtered.length);
      info.textContent = filtered.length ? "Showing " + inr(from + 1) + " to " + inr(to) + " of " + inr(filtered.length) : "No matching rows";
      prev.disabled = page === 0; next.disabled = to >= filtered.length;
    }
    var search = h("input", {
      class: "in", type: "search", placeholder: "Search loan no, name...", "aria-label": "Search this table",
      oninput: function () {
        q = search.value.trim().toLowerCase(); page = 0;
        filtered = q ? rows.filter(function (r) { return r.join(" ").toLowerCase().indexOf(q) >= 0; }) : rows;
        draw();
      }
    });
    prev = h("button", { type: "button", class: "btn sm", text: "Previous", onclick: function () { page--; draw(); } });
    next = h("button", { type: "button", class: "btn sm", text: "Next", onclick: function () { page++; draw(); } });
    wrap.appendChild(h("div", { class: "tbar" }, search,
      data.truncated ? h("span", { class: "muted small", text: "Showing the first " + inr(rows.length) + " of " + inr(data.total) + ". The full list is in the checklist file." }) : null));
    wrap.appendChild(h("div", { class: "tscroll tablewrap" }, h("table", { class: "t" },
      h("thead", null, h("tr", null, data.columns.map(function (c, i) { return h("th", { class: numCols[i] ? "c-num" : null, text: c }); }))), body)));
    wrap.appendChild(h("div", { class: "pager" }, info, h("span", { class: "row" }, prev, next)));
    draw();
    return wrap;
  }

  CF.h = h; CF.clear = clear; CF.inr = inr; CF.rupees = rupees; CF.crore = crore; CF.plural = plural;
  CF.fmtDate = fmtDate; CF.fmtDateTime = fmtDateTime; CF.monthLabel = monthLabel; CF.shiftMonth = shiftMonth;
  CF.isoDate = isoDate; CF.cycleOf = cycleOf; CF.CYCLE_TEXT = CYCLE_TEXT; CF.fmtSize = fmtSize;
  CF.pill = pill; CF.statusPill = statusPill; CF.toast = toast; CF.modal = modal; CF.saveBlob = saveBlob;
  CF.dataTable = dataTable; CF.parseISO = parseISO;
})();
