// 최소한의 UI 상호작용: 섹션 탭 활성화, SVG 모듈 클릭 시 상세 설명 표시.
(function () {
  "use strict";

  // 현재 화면에 보이는 섹션에 맞춰 상단 탭을 활성화한다.
  var tabs = Array.prototype.slice.call(document.querySelectorAll(".tab"));
  var sections = tabs
    .map(function (t) { return document.querySelector(t.getAttribute("href")); })
    .filter(Boolean);

  function setActive(id) {
    tabs.forEach(function (t) {
      t.classList.toggle("active", t.getAttribute("href") === "#" + id);
    });
  }

  if ("IntersectionObserver" in window) {
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) { if (e.isIntersecting) setActive(e.target.id); });
    }, { rootMargin: "-40% 0px -55% 0px" });
    sections.forEach(function (s) { observer.observe(s); });
  }

  // SVG 모듈 블록(<g class="svg-module" data-title="..." data-desc="...">)을 클릭하거나
  // 키보드(Enter·Space)로 고르면 상세 패널을 표시한다. 블록이 겹쳐 있으면 가장 안쪽 블록을 고른다.
  // 다이어그램마다 data-detail 속성에 적은 id의 상세 패널을 쓴다.
  document.querySelectorAll("svg[data-detail]").forEach(function (diagram) {
    var detail = document.getElementById(diagram.getAttribute("data-detail"));
    if (detail) bind(diagram, detail);
  });

  function bind(diagram, detail) {
    var select = function (mod) {
      diagram.querySelectorAll(".svg-module.selected").forEach(function (m) {
        m.classList.remove("selected");
      });
      mod.classList.add("selected");
      detail.textContent = "";
      var h = document.createElement("strong");
      h.textContent = mod.getAttribute("data-title") || "";
      var p = document.createElement("p");
      p.style.margin = "4px 0 0";
      p.textContent = mod.getAttribute("data-desc") || "";
      detail.appendChild(h);
      detail.appendChild(p);
      detail.hidden = false;
    };
    diagram.addEventListener("click", function (ev) {
      var mod = ev.target.closest ? ev.target.closest(".svg-module") : null;
      if (mod) select(mod);
    });
    diagram.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      var mod = ev.target.closest ? ev.target.closest(".svg-module") : null;
      if (!mod) return;
      ev.preventDefault();
      select(mod);
    });
  }
})();
