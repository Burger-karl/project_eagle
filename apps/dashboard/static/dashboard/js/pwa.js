/*
 * Progressive web app glue: registers the service worker (/sw.js, scope "/") and
 * shows an "Install app" button when the browser offers installation.
 */
(function () {
  "use strict";

  if ("serviceWorker" in navigator && window.isSecureContext) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () { /* the app still works without it */ });
    });
  }

  // Chrome and Edge: keep the install prompt and offer it from our own button.
  var deferred = null;
  var button = document.getElementById("install-app");
  window.addEventListener("beforeinstallprompt", function (e) {
    e.preventDefault();
    deferred = e;
    if (button) button.classList.remove("hidden");
  });
  if (button) {
    button.addEventListener("click", function () {
      if (!deferred) return;
      deferred.prompt();
      deferred.userChoice.finally(function () {
        deferred = null;
        button.classList.add("hidden");
      });
    });
  }
  window.addEventListener("appinstalled", function () {
    if (button) button.classList.add("hidden");
  });

  // Offline page: try the dashboard again.
  var retry = document.getElementById("retry");
  if (retry) retry.addEventListener("click", function () { location.href = "/dashboard/"; });
})();
