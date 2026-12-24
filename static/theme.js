// Applies the saved theme before first paint; adds a Sun/Moon button on pages without one.
(function () {
  var root = document.documentElement, key = "datamind-theme", saved;
  try { saved = localStorage.getItem(key); } catch (e) {}
  root.dataset.theme = saved === "dark" ? "dark" : "light";
  document.addEventListener("DOMContentLoaded", function () {
    if (document.getElementById("theme-toggle")) return;
    var b = document.createElement("button");
    b.type = "button"; b.className = "theme-fab";
    function paint() {
      var dark = root.dataset.theme === "dark";
      b.textContent = dark ? "\u2600" : "\u263E";
      b.title = "Switch to " + (dark ? "light" : "dark") + " mode";
      b.setAttribute("aria-label", b.title);
    }
    b.onclick = function () {
      root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
      try { localStorage.setItem(key, root.dataset.theme); } catch (e) {}
      paint();
    };
    paint(); document.body.appendChild(b);
  });
})();
