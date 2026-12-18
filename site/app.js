(() => {
  "use strict";

  const THEME_KEY = "yt2rutube_site_theme";
  const RELEASE_API = "https://api.github.com/repos/Ozimnadius/yt-to-rutube/releases/latest";
  const RELEASE_DOWNLOAD_PREFIX = "https://github.com/Ozimnadius/yt-to-rutube/releases/download/";

  // Переключение светлой и тёмной темы
  const themeBtn = document.getElementById("theme-toggle");
  const root = document.documentElement;

  function applyTheme(theme) {
    root.setAttribute("data-theme", theme);
    if (!themeBtn) return;
    const isDark = theme === "dark";
    themeBtn.setAttribute("aria-pressed", String(isDark));
    themeBtn.setAttribute("title", isDark ? "Переключить на светлую тему" : "Переключить на тёмную тему");
    themeBtn.setAttribute("aria-label", isDark ? "Переключить на светлую тему" : "Переключить на тёмную тему");
    themeBtn.textContent = isDark ? "☀" : "☾";
  }

  const initialTheme = root.getAttribute("data-theme") || "light";
  applyTheme(initialTheme);

  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyTheme(next);
      try {
        localStorage.setItem(THEME_KEY, next);
      } catch {
        // Игнорируем ограничения хранилища в приватном режиме браузера
      }
    });
  }

  // Интерактивные вкладки превью интерфейса приложения
  const tabs = Array.from(document.querySelectorAll('[role="tab"][data-demo-tab]'));
  const panels = Array.from(document.querySelectorAll('[role="tabpanel"][data-demo-panel]'));

  function activateTab(targetTab, shouldFocus) {
    const key = targetTab.getAttribute("data-demo-tab");
    tabs.forEach((tab) => {
      const active = tab === targetTab;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
    });
    panels.forEach((panel) => {
      panel.hidden = panel.getAttribute("data-demo-panel") !== key;
    });
    if (shouldFocus) {
      targetTab.focus();
    }
  }

  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => activateTab(tab, false));
    tab.addEventListener("keydown", (event) => {
      if (event.key === "ArrowRight") {
        event.preventDefault();
        activateTab(tabs[(index + 1) % tabs.length], true);
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        activateTab(tabs[(index - 1 + tabs.length) % tabs.length], true);
      } else if (event.key === "Home") {
        event.preventDefault();
        activateTab(tabs[0], true);
      } else if (event.key === "End") {
        event.preventDefault();
        activateTab(tabs[tabs.length - 1], true);
      }
    });
  });

  // Копирование команды проверки SHA-256
  const copyBtn = document.getElementById("copy-sha-cmd");
  const shaCmdEl = document.getElementById("sha-command");

  if (copyBtn && shaCmdEl) {
    copyBtn.addEventListener("click", async () => {
      const text = (shaCmdEl.textContent || "").trim();
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        copyBtn.textContent = "Скопировано";
        window.setTimeout(() => {
          copyBtn.textContent = "Скопировать";
        }, 2000);
      } catch {
        copyBtn.textContent = "Выделите текст";
        window.setTimeout(() => {
          copyBtn.textContent = "Скопировать";
        }, 2000);
      }
    });
  }

  // Подстановка актуальной ссылки и версии из GitHub Releases API (с откатом на /releases/latest)
  function isSafeReleaseUrl(url) {
    return typeof url === "string" && url.startsWith(RELEASE_DOWNLOAD_PREFIX);
  }

  function formatMegabytes(bytes) {
    if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes <= 0) {
      return "";
    }
    return `${(bytes / (1024 * 1024)).toFixed(1).replace(".", ",")} МБ`;
  }

  async function hydrateLatestRelease() {
    try {
      const response = await fetch(RELEASE_API, {
        headers: { Accept: "application/vnd.github+json" },
      });
      if (!response.ok) return;
      const data = await response.json();
      const tag = typeof data.tag_name === "string" ? data.tag_name.trim() : "";
      const assets = Array.isArray(data.assets) ? data.assets : [];

      const exeAsset = assets.find(
        (item) =>
          typeof item.name === "string" &&
          /^yt-to-rutube-Setup-.+\.exe$/i.test(item.name) &&
          isSafeReleaseUrl(item.browser_download_url)
      );
      const zipAsset = assets.find(
        (item) =>
          typeof item.name === "string" &&
          /^yt-to-rutube-.+-win64-portable\.zip$/i.test(item.name) &&
          isSafeReleaseUrl(item.browser_download_url)
      );
      const shaAsset = assets.find(
        (item) =>
          item.name === "SHA256SUMS.txt" && isSafeReleaseUrl(item.browser_download_url)
      );

      if (tag) {
        document.querySelectorAll("[data-release-version]").forEach((el) => {
          el.textContent = tag;
        });
      }

      if (exeAsset) {
        const sizeLabel = formatMegabytes(exeAsset.size);
        document.querySelectorAll("[data-download-exe]").forEach((link) => {
          link.setAttribute("href", exeAsset.browser_download_url);
        });
        const metaEl = document.getElementById("release-file-meta");
        if (metaEl && sizeLabel) {
          metaEl.textContent = `${exeAsset.name} (${sizeLabel})`;
        }
        if (shaCmdEl) {
          shaCmdEl.textContent = `certutil -hashfile ${exeAsset.name} SHA256`;
        }
      }

      if (zipAsset) {
        document.querySelectorAll("[data-download-zip]").forEach((link) => {
          link.setAttribute("href", zipAsset.browser_download_url);
        });
      }

      if (shaAsset) {
        document.querySelectorAll("[data-download-sha]").forEach((link) => {
          link.setAttribute("href", shaAsset.browser_download_url);
        });
      }
    } catch {
      // При сетевой ошибке остаются рабочие резервные ссылки на /releases/latest
    }
  }

  hydrateLatestRelease();
})();
