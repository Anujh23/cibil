(function () {
  var params = new URLSearchParams(location.search);
  var note = document.getElementById("note");
  if (params.get("reason") === "idle") {
    note.textContent = "You were logged out after 30 minutes of no activity. Please log in again.";
    note.classList.remove("hide");
  }
  var form = document.getElementById("f");
  var msg = document.getElementById("msg");
  var go = document.getElementById("go");
  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    msg.textContent = "";
    go.disabled = true;
    try {
      var r = await fetch("/api/login", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: document.getElementById("email").value, password: document.getElementById("pw").value })
      });
      if (r.ok) { location.href = "/"; return; }
      var j = await r.json().catch(function () { return {}; });
      msg.textContent = typeof j.detail === "string" ? j.detail : "Login failed. Check your email and password.";
    } catch (err) {
      msg.textContent = "Could not reach the server. Check your connection and try again.";
    }
    go.disabled = false;
  });
})();
