// 在首帧之前定好主题，避免深色下先闪一下白屏
(function () {
  var saved = null;
  try { saved = localStorage.getItem("vd-theme"); } catch (e) {}
  var dark = saved ? saved === "dark"
    : !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
})();
