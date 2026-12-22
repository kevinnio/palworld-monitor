(function () {
  "use strict";

  var RELEASES_BASE = "https://github.com/kevinnio/palworld-monitor/releases";
  var DOWNLOADS = {
    windows: {
      label: "Download for Windows",
      url: RELEASES_BASE + "/latest/download/palworld-monitor-windows.exe",
      altLabel: "Linux",
      altUrl: RELEASES_BASE + "/latest/download/palworld-monitor-linux",
    },
    linux: {
      label: "Download for Linux",
      url: RELEASES_BASE + "/latest/download/palworld-monitor-linux",
      altLabel: "Windows",
      altUrl: RELEASES_BASE + "/latest/download/palworld-monitor-windows.exe",
    },
  };

  var PALETTES = {
    cattiva: {
      desktopShot: "assets/dashboard-cattiva-desktop.webp",
      mobileShot: "assets/dashboard-cattiva-mobile.webp",
      shotAlt: "palworld-monitor Cattiva theme dashboard showing live server status, player list, and controls",
      themeColor: "#170f10",
    },
    sekhmet: {
      desktopShot: "assets/dashboard-sekhmet-desktop.webp",
      mobileShot: "assets/dashboard-sekhmet-mobile.webp",
      shotAlt: "palworld-monitor Sekhmet theme dashboard showing live server status, player list, and controls",
      themeColor: "#10121c",
    },
    solenne: {
      desktopShot: "assets/dashboard-solenne-desktop.webp",
      mobileShot: "assets/dashboard-solenne-mobile.webp",
      shotAlt: "palworld-monitor Solenne theme dashboard showing live server status, player list, and controls",
      themeColor: "#0b0b0c",
    },
  };

  function detectHostOs() {
    var platform = "";
    if (navigator.userAgentData && typeof navigator.userAgentData.platform === "string") {
      platform = navigator.userAgentData.platform.toLowerCase();
    } else if (typeof navigator.platform === "string") {
      platform = navigator.platform.toLowerCase();
    }
    var ua = (navigator.userAgent || "").toLowerCase();

    if (/android|iphone|ipad|ipod|windows phone/.test(ua)) {
      return null;
    }
    if (platform.indexOf("win") !== -1 || ua.indexOf("windows") !== -1) {
      return "windows";
    }
    if (platform.indexOf("linux") !== -1 || ua.indexOf("linux") !== -1) {
      return "linux";
    }
    return null;
  }

  function initDownloadLink() {
    var cta = document.getElementById("downloadCta");
    var alt = document.getElementById("altDownloads");
    if (!cta) return;

    var osKey = detectHostOs();
    var info = osKey ? DOWNLOADS[osKey] : null;
    if (!info) return;

    cta.textContent = info.label;
    cta.setAttribute("href", info.url);
    cta.removeAttribute("target");
    cta.removeAttribute("rel");

    if (alt) {
      alt.textContent = "Also available for ";
      var altLink = document.createElement("a");
      altLink.setAttribute("href", info.altUrl);
      altLink.textContent = info.altLabel;
      alt.appendChild(altLink);
    }
  }

  function initPaletteSwitcher() {
    var buttons = document.querySelectorAll("[data-palette-btn]");
    var mobileSource = document.getElementById("dashboardSourceMobile");
    var screenshot = document.getElementById("dashboardScreenshot");
    var themeMeta = document.querySelector('meta[name="theme-color"]');

    function applyPalette(key) {
      var info = PALETTES[key] || PALETTES.cattiva;
      document.documentElement.setAttribute("data-palette", key);
      if (themeMeta) {
        themeMeta.setAttribute("content", info.themeColor);
      }
      if (mobileSource) {
        mobileSource.setAttribute("srcset", info.mobileShot);
      }
      if (screenshot) {
        screenshot.setAttribute("src", info.desktopShot);
        screenshot.setAttribute("alt", info.shotAlt);
      }
      buttons.forEach(function (btn) {
        var active = btn.getAttribute("data-palette-btn") === key;
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      });
    }

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        applyPalette(btn.getAttribute("data-palette-btn"));
      });
    });

    var paletteKeys = Object.keys(PALETTES);
    var initialKey = paletteKeys[Math.floor(Math.random() * paletteKeys.length)];
    applyPalette(initialKey);
  }

  document.addEventListener("DOMContentLoaded", function () {
    initDownloadLink();
    initPaletteSwitcher();
  });
})();
