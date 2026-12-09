/* Admin: users. */
(function () {
  "use strict";
  var CF = window.CF, h = CF.h;

  async function render(main, route, alive) {
    var data = await CF.api("/api/admin/users");
    if (!alive()) return;
    var holder = h("div");
    var draw = function (users) {
      CF.clear(holder);
      var body = h("tbody");
      users.forEach(function (u) {
        var me = u.id === CF.me.id;
        body.appendChild(h("tr", null,
          h("td", null, h("b", { text: u.name }), me ? " (you)" : ""), h("td", { text: u.email }), h("td", { text: u.role === "admin" ? "Admin" : "User" }),
          h("td", null, u.is_active ? CF.pill("ok", "Active") : CF.pill("neu", "Disabled")),
          h("td", { text: u.last_login_at ? CF.fmtDateTime(u.last_login_at) : "Never" }),
          h("td", { class: "right nowrap" },
            me ? null : h("button", { type: "button", class: "btn sm", text: u.is_active ? "Disable" : "Enable", onclick: function () { toggle(u); } }), " ",
            h("button", { type: "button", class: "btn sm", text: "Reset password", onclick: function () { reset(u); } }))));
      });
      holder.appendChild(h("div", { class: "card tablewrap" }, h("table", { class: "t" },
        h("thead", null, h("tr", null, ["Name", "Email", "Role", "Status", "Last login", ""].map(function (t) { return h("th", { text: t }); }))), body)));
    };
    var users = data.users;
    async function reload() { users = (await CF.api("/api/admin/users")).users; draw(users); }
    async function toggle(u) {
      try { await CF.api("/api/admin/users/" + u.id + (u.is_active ? "/disable" : "/enable"), { method: "POST", json: {} }); CF.toast(u.name + (u.is_active ? " disabled." : " enabled.")); await reload(); }
      catch (e) { CF.toast(e.message); }
    }
    function reset(u) {
      var pw = h("input", { class: "in", type: "text", id: "rp", autocomplete: "off" });
      var err = h("div", { class: "err-inline", role: "alert" });
      CF.modal("Reset password for " + u.name, h("div", null, h("label", { class: "f", for: "rp", text: "New temporary password" }), pw,
        h("div", { class: "hint", text: "At least 10 characters. Tell the user to keep it private. Their current sessions end." }), err),
        [{ label: "Cancel" }, { label: "Reset password", primary: true, onclick: async function (close) {
          try { await CF.api("/api/admin/users/" + u.id + "/reset-password", { method: "POST", json: { password: pw.value } }); close(); CF.toast("Password reset for " + u.name + "."); }
          catch (e) { err.textContent = e.message; }
        } }]);
      pw.focus();
    }
    function addUser() {
      var f = { email: h("input", { class: "in", type: "email", id: "au-email", autocomplete: "off" }), name: h("input", { class: "in", type: "text", id: "au-name", autocomplete: "off" }),
        role: h("select", { class: "in", id: "au-role" }, h("option", { value: "user", text: "User" }), h("option", { value: "admin", text: "Admin" })),
        pw: h("input", { class: "in", type: "text", id: "au-pw", autocomplete: "off" }) };
      var err = h("div", { class: "err-inline", role: "alert" });
      function row(l, id, el, hint) { return h("div", { class: "field" }, h("label", { class: "f", for: id, text: l }), el, hint ? h("div", { class: "hint", text: hint }) : null); }
      CF.modal("Add user", h("div", null, row("Email", "au-email", f.email), row("Name", "au-name", f.name), row("Role", "au-role", f.role),
        row("Temporary password", "au-pw", f.pw, "At least 10 characters. Share it privately; the user should change it."), err),
        [{ label: "Cancel" }, { label: "Add user", primary: true, onclick: async function (close) {
          try { await CF.api("/api/admin/users", { method: "POST", json: { email: f.email.value, name: f.name.value, role: f.role.value, password: f.pw.value } }); close(); CF.toast("User added."); await reload(); }
          catch (e) { err.textContent = e.message; }
        } }]);
      f.email.focus();
    }
    main.appendChild(h("div", { class: "pagehead" }, h("div", null, h("h1", { text: "Users" }), h("p", { text: "Who can log in. There is no sign-up; add people here." })),
      h("button", { type: "button", class: "btn primary", text: "Add user", onclick: addUser })));
    main.appendChild(holder);
    draw(users);
  }

  CF.routes.users = { title: "Users", render: render };
})();
