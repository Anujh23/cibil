/* Shell + hash router. Views register themselves with CF.routes. */
(function () {
  "use strict";
  var CF = window.CF, h = CF.h;
  CF.routes = CF.routes || {};
  CF.me = null;
  var main, nav;

  function parseHash() {
    var raw = (location.hash || "#/home").slice(1);
    var qi = raw.indexOf("?"), path = qi >= 0 ? raw.slice(0, qi) : raw;
    var params = {};
    if (qi >= 0) new URLSearchParams(raw.slice(qi + 1)).forEach(function (v, k) { params[k] = v; });
    var parts = path.split("/").filter(Boolean);
    return { name: parts[0] || "home", arg: parts[1], params: params };
  }

  function navLink(href, label, key) {
    return h("a", { href: href, "data-nav": key, text: label });
  }

  function buildShell() {
    var root = document.getElementById("app");
    CF.clear(root);
    nav = h("nav", { class: "nav", "aria-label": "Main" },
      navLink("#/home", "Home", "home"), navLink("#/new", "New file", "new"), navLink("#/history", "History", "history"),
      CF.me.role === "admin" ? navLink("#/users", "Users", "users") : null);
    main = h("main", { id: "main", class: "wrap", tabindex: "-1" });
    root.appendChild(h("a", { class: "skip", href: "#main", text: "Skip to content" }));
    root.appendChild(h("header", { class: "top" },
      h("div", { class: "logo", text: "CIBIL File Desk" }), nav, h("div", { class: "spacer" }),
      h("div", { class: "user" },
        h("div", { class: "avatar", "aria-hidden": "true", text: (CF.me.name || "?").trim().charAt(0).toUpperCase() }),
        h("span", { class: "who", text: CF.me.name }),
        h("button", { type: "button", class: "btn sm", text: "Log out", onclick: logout }))));
    root.appendChild(main);
    root.querySelector(".skip").addEventListener("click", function (e) { e.preventDefault(); main.focus(); });
  }

  async function logout() {
    try { await CF.api("/api/logout", { method: "POST", json: {} }); } catch (e) { /* ignore */ }
    CF.signedIn = false;
    location.href = "/login.html";
  }

  var token = 0;
  async function render() {
    var r = parseHash(), my = ++token;
    var key = r.name === "run" || r.name === "review" ? (r.name === "review" ? "new" : "history") : r.name;
    Array.prototype.forEach.call(nav.querySelectorAll("a"), function (a) {
      var on = a.getAttribute("data-nav") === key;
      a.classList.toggle("on", on);
      if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    var view = CF.routes[r.name];
    CF.clear(main);
    if (!view || (r.name === "users" && CF.me.role !== "admin")) {
      main.appendChild(h("div", { class: "card empty" }, h("b", { text: "Page not found" }),
        h("a", { href: "#/home", text: "Go to Home" })));
      return;
    }
    document.title = (view.title || "CIBIL File Desk") + " - CIBIL File Desk";
    try {
      await view.render(main, r, function () { return my === token; });
    } catch (e) {
      if (my !== token) return;
      CF.clear(main);
      main.appendChild(h("div", { class: "err-box", role: "alert" }, h("b", { text: "This page could not load. " }), e.message || "Try again.",
        e.errorId ? h("div", { class: "small mt1", text: "Error id: " + e.errorId + " (quote this to the analyst)" }) : null,
        h("div", { class: "mt2" }, h("button", { type: "button", class: "btn sm", text: "Try again", onclick: render }))));
    }
    if (my === token) window.scrollTo(0, 0);
  }

  async function boot() {
    try { CF.me = await CF.api("/api/me"); }
    catch (e) { location.href = "/login.html"; return; }
    CF.signedIn = true;
    buildShell();
    window.addEventListener("hashchange", render);
    render();
  }

  CF.render = render;
  document.addEventListener("DOMContentLoaded", boot);
})();
