// Apply the saved appearance before first paint. Theme changes live in Settings.
(function () {
  var root = document.documentElement;
  var theme = "light";
  try {
    var saved = localStorage.getItem("datamind-theme-preference") || localStorage.getItem("datamind-theme");
    theme = saved === "dark" ? "dark" : "light";
  } catch (error) {
    theme = root.dataset.theme === "dark" ? "dark" : "light";
  }
  root.dataset.theme = theme;
})();
