/* fetch wrapper. JSON + multipart, same-origin cookies, 401 -> login, plain errors. */
(function () {
  "use strict";
  var CF = window.CF = window.CF || {};

  function ApiError(status, body) {
    var d = body && body.detail;
    this.status = status;
    this.message = typeof d === "string" ? d : (d && d.message) || (status === 0 ? "Could not reach the server. Check your connection and try again." : "Something went wrong.");
    this.blockers = (d && d.blockers) || [];
    this.checks = (d && d.checks) || [];
    this.files = (d && d.files) || {};
    this.errorId = (body && body.error_id) || null;
  }
  ApiError.prototype = Object.create(Error.prototype);

  function goLogin() {
    var idle = CF.signedIn ? "?reason=idle" : "";
    CF.signedIn = false;
    location.href = "/login.html" + idle;
  }

  // opts: {method, json, form (FormData), signal}
  async function api(path, opts) {
    opts = opts || {};
    var init = { method: opts.method || "GET", credentials: "same-origin", headers: {}, signal: opts.signal };
    if (opts.json !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.json); }
    else if (opts.form) { init.body = opts.form; }
    var r;
    try { r = await fetch(path, init); }
    catch (e) { if (e && e.name === "AbortError") throw e; throw new ApiError(0, null); }
    if (r.status === 401) { goLogin(); return new Promise(function () {}); }
    var body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) {
      var err = new ApiError(r.status, body);
      if (r.status === 413 && !(body && body.detail)) err.message = "The files are too big for the upload limit" + (CF.maxUploadMb > 0 ? " (" + CF.maxUploadMb + " MB in total)." : ".");
      throw err;
    }
    return body;
  }

  CF.api = api;
  CF.ApiError = ApiError;
  CF.apiGet = function (p) { return api(p); };
  CF.apiPost = function (p, json) { return api(p, { method: "POST", json: json === undefined ? {} : json }); };
})();
