/* Cloud Index Hub — Zero-build modular frontend application. */
(function () {
  "use strict";

  const U = window.HubUtils;

  const state = {
    view: "overview",
    platforms: [],
    accounts: [],
    accountsByTag: {},
    scanStatus: { running_accounts: [], has_active_jobs: false, accounts: {} },
    snapshots: {},

    // Browse state
    browse: {
      accountTag: "",
      path: "",
      items: [],
      total: 0,
      offset: 0,
      hasMore: false,
      searchMode: false,
      searchQuery: "",
    },

    // Global search state
    search: {
      q: "",
      platform: "",
      accountTag: "",
      entryType: "",
      category: "",
      pathPrefix: "",
      items: [],
      total: 0,
      offset: 0,
      hasMore: false,
    },

    // Analytics state
    analytics: {
      platform: "",
      accountTag: "",
      category: "",
      topLimit: 50,
      data: null,
      loadedOnce: false,
    },

    // Duplicates state
    dup: {
      minSize: 1048576,
      platform: "",
      scope: "cross_account",
      q: "",
      excludeNoise: true,
      olderOnly: false,
      groups: [],
      totalGroups: 0,
      offset: 0,
      hasMore: false,
      expandedKeys: new Set(),
      loadedOnce: false,
    },

    pollTimer: null,
    wasActiveJobs: false,

    // Settings state
    settings: {
      loadedOnce: false,
      gateway: null,
      configuredAccounts: [],
      discoveredMounts: [],
      scheduler: null,
    },

    // One-click Add Cloud Drive Wizard state
    wizard: {
      platform: "baidu",
      sessionId: "",
      pollTimer: null,
    },

    // In-app software updater state
    updater: {
      data: null,
      pollTimer: null,
    },
  };

  // ---------------------------------------------------------------------------
  // API & Toast helpers
  // ---------------------------------------------------------------------------
  async function apiFetch(url, options) {
    const resp = await fetch(url, options);
    if (!resp.ok) {
      let detail = "请求失败 (" + resp.status + ")";
      try {
        const body = await resp.json();
        if (body && body.detail) detail = body.detail;
      } catch (_e) {
        // ignore JSON parse error
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  function showToast(message, isError) {
    const container = document.getElementById("toastContainer");
    const el = document.createElement("div");
    el.className = "toast" + (isError ? " toast-error" : "");
    el.textContent = message;
    container.appendChild(el);
    setTimeout(function () {
      el.remove();
    }, 3200);
  }

  async function copyToClipboard(text, label) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      showToast((label || "已复制路径") + "：" + text);
    } catch (_err) {
      showToast("复制失败，请手动复制", true);
    }
  }

  // ---------------------------------------------------------------------------
  // Theme Toggle (Light / Dark)
  // ---------------------------------------------------------------------------
  function syncThemeButton() {
    const btn = document.getElementById("btnThemeToggle");
    if (!btn) return;
    const isDark = document.documentElement.dataset.theme === "dark";
    btn.textContent = isDark ? "☀ 浅色" : "☾ 深色";
  }

  function toggleTheme() {
    const isDark = document.documentElement.dataset.theme === "dark";
    const next = isDark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("hub_theme", next);
    } catch (_e) {}
    syncThemeButton();
  }

  // ---------------------------------------------------------------------------
  // URL Hash Navigation
  // ---------------------------------------------------------------------------
  function syncUrlHash(replace) {
    let params = {};
    if (state.view === "browse") {
      params = { account: state.browse.accountTag, path: state.browse.path };
      if (state.browse.searchMode && state.browse.searchQuery) {
        params.q = state.browse.searchQuery;
      }
    } else if (state.view === "search") {
      params = {
        q: state.search.q,
        platform: state.search.platform,
        account: state.search.accountTag,
        type: state.search.entryType,
        category: state.search.category,
        prefix: state.search.pathPrefix,
      };
    } else if (state.view === "analytics") {
      params = {
        platform: state.analytics.platform,
        account: state.analytics.accountTag,
        category: state.analytics.category,
        top: state.analytics.topLimit,
      };
    } else if (state.view === "duplicates") {
      params = {
        min_size: state.dup.minSize,
        platform: state.dup.platform,
        scope: state.dup.scope,
        q: state.dup.q,
      };
    }
    const nextHash = U.serializeHashState(state.view, params);
    if (window.location.hash !== nextHash) {
      if (replace) {
        history.replaceState(null, "", nextHash);
      } else {
        history.pushState(null, "", nextHash);
      }
    }
  }

  function switchView(viewName, skipHashPush) {
    const valid = ["overview", "browse", "search", "analytics", "duplicates", "settings"];
    const target = valid.indexOf(viewName) !== -1 ? viewName : "overview";
    state.view = target;

    document.querySelectorAll(".nav-tab").forEach(function (btn) {
      btn.classList.toggle("active", btn.dataset.view === target);
    });
    document.querySelectorAll(".view-panel").forEach(function (panel) {
      panel.classList.toggle("active", panel.id === "view-" + target);
    });

    if (!skipHashPush) syncUrlHash(false);

    if (target === "browse") {
      if (!state.browse.accountTag && state.accounts.length > 0) {
        const first = state.accounts[0];
        openBrowse(first.tag, first.root_path, true);
      }
    } else if (target === "analytics") {
      loadAnalytics();
    } else if (target === "duplicates" && !state.dup.loadedOnce) {
      loadDuplicates(true);
    } else if (target === "settings") {
      loadSettingsView();
    }
  }

  // ---------------------------------------------------------------------------
  // Accounts & Smart Scan Polling
  // ---------------------------------------------------------------------------
  async function loadAccounts() {
    const data = await apiFetch("/api/accounts");
    state.platforms = data.platforms || [];
    state.accounts = data.accounts || [];
    state.accountsByTag = {};
    state.accounts.forEach(function (acc) {
      state.accountsByTag[acc.tag] = acc;
    });
    populateFilterSelects();
    renderOverview();
    renderBrowseSidebar();
  }

  function populateFilterSelects() {
    const platformSelects = [
      document.getElementById("searchPlatformSelect"),
      document.getElementById("dupPlatformSelect"),
      document.getElementById("analyticsPlatformSelect"),
    ];
    platformSelects.forEach(function (sel) {
      if (!sel) return;
      const current = sel.value;
      sel.innerHTML = '<option value="">全部平台</option>';
      state.platforms.forEach(function (p) {
        const opt = document.createElement("option");
        opt.value = p;
        opt.textContent = p;
        sel.appendChild(opt);
      });
      sel.value = current;
    });

    const accSelects = [
      document.getElementById("searchAccountSelect"),
      document.getElementById("analyticsAccountSelect"),
    ];
    accSelects.forEach(function (accSel) {
      if (!accSel) return;
      const curAcc = accSel.value;
      accSel.innerHTML = '<option value="">全部账号</option>';
      state.accounts.forEach(function (acc) {
        const opt = document.createElement("option");
        opt.value = acc.tag;
        opt.textContent = acc.display_name + " (" + acc.tag + ")";
        accSel.appendChild(opt);
      });
      accSel.value = curAcc;
    });
  }

  async function pollScanStatus() {
    try {
      const status = await apiFetch("/api/scan-status");
      state.scanStatus = status;
      updateGlobalScanBadge();
      renderOverview();

      const hasActive = Boolean(status.has_active_jobs);
      if (state.wasActiveJobs && !hasActive) {
        // Scan just finished: invalidate snapshot cache and refresh stats/view
        state.snapshots = {};
        await loadAccounts();
        if (state.view === "browse" && state.browse.accountTag) {
          await loadBrowseTree(true);
        }
        showToast("后台扫描任务已完成，已刷新最新索引");
      }
      state.wasActiveJobs = hasActive;

      if (hasActive && document.visibilityState === "visible") {
        scheduleNextPoll();
      } else {
        stopPolling();
      }
    } catch (_err) {
      stopPolling();
    }
  }

  function scheduleNextPoll() {
    stopPolling();
    state.pollTimer = setTimeout(pollScanStatus, 3000);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function updateGlobalScanBadge() {
    const badge = document.getElementById("globalScanBadge");
    const running = state.scanStatus.running_accounts || [];
    if (running.length > 0) {
      badge.className = "status-pill status-running";
      badge.textContent = "扫描中 (" + running.join(", ") + ")";
    } else {
      badge.className = "status-pill status-idle";
      badge.textContent = "空闲";
    }
  }

  async function triggerRescan(accountTag, path) {
    const params = new URLSearchParams({ force_refresh: "true" });
    if (path) params.set("path", path);
    try {
      await apiFetch(
        "/api/accounts/" + encodeURIComponent(accountTag) + "/rescan?" + params.toString(),
        { method: "POST" }
      );
      showToast("已发起增量重扫：" + accountTag + (path ? " (" + path + ")" : ""));
      state.wasActiveJobs = true;
      await pollScanStatus();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function triggerCancel(accountTag) {
    try {
      await apiFetch("/api/accounts/" + encodeURIComponent(accountTag) + "/cancel", {
        method: "POST",
      });
      showToast("已发送中止扫描请求：" + accountTag);
      await pollScanStatus();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ---------------------------------------------------------------------------
  // 1. Overview Rendering
  // ---------------------------------------------------------------------------
  function renderStatusBadge(acc, live) {
    if (live && live.is_running) {
      return '<span class="badge badge-info">扫描中 (' + (live.scanned_dirs || 0) + " 目录)</span>";
    }
    if (acc.health_status === "auth_error") {
      return '<span class="badge badge-danger">需在 AList 重新授权</span>';
    }
    const cd = live ? live.cooldown_remaining : acc.cooldown_remaining;
    if (cd > 0) {
      return '<span class="badge badge-warn">冷却中 ' + cd + "s</span>";
    }
    if (live && live.status === "interrupted") {
      return '<span class="badge badge-warn">上次异常中断</span>';
    }
    if (live && live.status === "error") {
      return '<span class="badge badge-danger">扫描出错</span>';
    }
    return '<span class="badge badge-ok">就绪</span>';
  }

  function renderOverview() {
    const root = document.getElementById("overviewRoot");
    const summaryEl = document.getElementById("overviewSummaryStats");

    const totalFiles = state.accounts.reduce(function (s, a) { return s + (a.file_count || 0); }, 0);
    const totalDirs = state.accounts.reduce(function (s, a) { return s + (a.dir_count || 0); }, 0);
    const totalSize = state.accounts.reduce(function (s, a) { return s + (a.total_size || 0); }, 0);

    summaryEl.innerHTML =
      '<div class="summary-chip">账号数<strong>' + state.accounts.length + "</strong></div>" +
      '<div class="summary-chip">文件数<strong>' + totalFiles.toLocaleString() + "</strong></div>" +
      '<div class="summary-chip">目录数<strong>' + totalDirs.toLocaleString() + "</strong></div>" +
      '<div class="summary-chip">总计容量<strong>' + U.escapeHtml(U.formatBytes(totalSize)) + "</strong></div>";

    if (state.accounts.length === 0) {
      root.innerHTML = '<div class="empty-state">暂无已配置账号，请检查 accounts.json</div>';
      return;
    }

    const grouped = {};
    state.accounts.forEach(function (acc) {
      const p = acc.platform || "other";
      if (!grouped[p]) grouped[p] = [];
      grouped[p].push(acc);
    });

    const htmlParts = [];
    Object.keys(grouped).sort().forEach(function (platform) {
      htmlParts.push('<div class="platform-section">');
      htmlParts.push('<h3 class="platform-heading">' + U.escapeHtml(platform) + "</h3>");
      htmlParts.push('<div class="account-grid">');

      grouped[platform].forEach(function (acc) {
        const live = (state.scanStatus.accounts || {})[acc.tag];
        const isRunning = Boolean(live && live.is_running);
        const snap = state.snapshots[acc.tag];
        const errMsg = (live && live.last_error) || acc.last_error;

        htmlParts.push('<article class="account-card">');
        htmlParts.push('<div class="account-card-head">');
        htmlParts.push(
          '<div><h4 class="account-card-title">' +
            U.escapeHtml(acc.display_name) +
            '</h4><div class="account-card-tag">' +
            U.escapeHtml(acc.tag) +
            " · " +
            U.escapeHtml(acc.root_path) +
            "</div></div>"
        );
        htmlParts.push(renderStatusBadge(acc, live));
        htmlParts.push("</div>");

        htmlParts.push('<div class="account-stats">');
        htmlParts.push('<div><div class="stat-label">文件数</div><div class="stat-val">' + (acc.file_count || 0).toLocaleString() + "</div></div>");
        htmlParts.push('<div><div class="stat-label">目录数</div><div class="stat-val">' + (acc.dir_count || 0).toLocaleString() + "</div></div>");
        htmlParts.push('<div><div class="stat-label">总大小</div><div class="stat-val">' + U.escapeHtml(U.formatBytes(acc.total_size)) + "</div></div>");
        htmlParts.push("</div>");

        htmlParts.push('<div class="account-card-meta">');
        htmlParts.push("<span>最近索引：" + U.escapeHtml(U.formatDateTime(acc.last_indexed_at)) + "</span>");
        if (live && live.last_message) {
          htmlParts.push("<span>任务状态：" + U.escapeHtml(live.last_message) + "</span>");
        }
        htmlParts.push("</div>");

        if (errMsg) {
          htmlParts.push('<div class="account-error-box">' + U.escapeHtml(errMsg) + "</div>");
        }

        htmlParts.push('<div class="account-card-actions">');
        htmlParts.push(
          '<button type="button" class="btn btn-primary btn-sm" data-action="open-browse" data-account="' +
            U.escapeHtml(acc.tag) +
            '" data-path="' +
            U.escapeHtml(acc.root_path) +
            '">浏览目录</button>'
        );
        if (isRunning) {
          htmlParts.push(
            '<button type="button" class="btn btn-danger btn-sm" data-action="cancel-scan" data-account="' +
              U.escapeHtml(acc.tag) +
              '">中止扫描</button>'
          );
        } else {
          htmlParts.push(
            '<button type="button" class="btn btn-secondary btn-sm" data-action="rescan" data-account="' +
              U.escapeHtml(acc.tag) +
              '">增量重扫</button>'
          );
        }
        htmlParts.push(
          '<button type="button" class="btn btn-ghost btn-sm" data-action="toggle-snapshot" data-account="' +
            U.escapeHtml(acc.tag) +
            '" data-path="' +
            U.escapeHtml(acc.root_path) +
            '">' +
            (snap ? "隐藏一级目录" : "一级目录快照") +
            "</button>"
        );
        htmlParts.push("</div>");

        if (snap) {
          htmlParts.push('<div class="snapshot-box">');
          if (snap.loading) {
            htmlParts.push('<span class="muted">加载中…</span>');
          } else if (snap.items.length === 0) {
            htmlParts.push('<span class="muted">暂无已索引的一级条目</span>');
          } else {
            htmlParts.push('<div class="snapshot-list">');
            snap.items.forEach(function (it) {
              const targetPath = it.is_dir ? it.full_path : acc.root_path;
              htmlParts.push(
                '<button type="button" class="snapshot-chip" data-action="open-browse" data-account="' +
                  U.escapeHtml(acc.tag) +
                  '" data-path="' +
                  U.escapeHtml(targetPath) +
                  '">' +
                  (it.is_dir ? "📁 " : "📄 ") +
                  U.escapeHtml(it.file_name) +
                  "</button>"
              );
            });
            htmlParts.push("</div>");
          }
          htmlParts.push("</div>");
        }

        htmlParts.push("</article>");
      });

      htmlParts.push("</div></div>");
    });

    root.innerHTML = htmlParts.join("");
  }

  async function toggleAccountSnapshot(accountTag, rootPath) {
    if (state.snapshots[accountTag]) {
      delete state.snapshots[accountTag];
      renderOverview();
      return;
    }
    state.snapshots[accountTag] = { loading: true, items: [] };
    renderOverview();
    try {
      const qs = new URLSearchParams({ account_tag: accountTag, path: rootPath, limit: "12" });
      const data = await apiFetch("/api/tree?" + qs.toString());
      state.snapshots[accountTag] = { loading: false, items: data.items || [] };
    } catch (err) {
      delete state.snapshots[accountTag];
      showToast(err.message, true);
    }
    renderOverview();
  }

  // ---------------------------------------------------------------------------
  // 2. Directory Browse + In-Account Search
  // ---------------------------------------------------------------------------
  function renderBrowseSidebar() {
    const el = document.getElementById("browseAccountList");
    if (state.accounts.length === 0) {
      el.innerHTML = '<div class="muted">暂无账号</div>';
      return;
    }
    el.innerHTML = state.accounts
      .map(function (acc) {
        const active = acc.tag === state.browse.accountTag ? " active" : "";
        return (
          '<button type="button" class="account-item-btn' +
          active +
          '" data-account="' +
          U.escapeHtml(acc.tag) +
          '">' +
          '<span class="account-item-name">' +
          U.escapeHtml(acc.display_name) +
          "</span>" +
          '<span class="account-item-sub">' +
          U.escapeHtml(acc.platform) +
          " · " +
          (acc.file_count || 0).toLocaleString() +
          " 文件</span>" +
          "</button>"
        );
      })
      .join("");
  }

  function renderBreadcrumbs() {
    const el = document.getElementById("browseBreadcrumbs");
    const acc = state.accountsByTag[state.browse.accountTag];
    const rootPath = acc ? acc.root_path : "/";
    const crumbs = U.splitBreadcrumbs(state.browse.path || rootPath, rootPath);
    el.innerHTML = crumbs
      .map(function (c, idx) {
        const sep = idx > 0 ? '<span class="crumb-sep">/</span>' : "";
        return (
          sep +
          '<button type="button" class="crumb-btn" data-path="' +
          U.escapeHtml(c.path) +
          '">' +
          U.escapeHtml(c.label) +
          "</button>"
        );
      })
      .join("");
  }

  async function openBrowse(accountTag, path, skipHash) {
    const acc = state.accountsByTag[accountTag];
    const rootPath = acc ? acc.root_path : "/" + accountTag;
    const prevAccount = state.browse.accountTag;
    const keepQuery = document.getElementById("chkBrowseKeepQuery").checked;

    state.browse.accountTag = accountTag;
    state.browse.path = U.normalizePath(path || rootPath);

    // 切号复用关键词时，清除旧路径前缀，在新账号全局执行关键词对比
    if (prevAccount && prevAccount !== accountTag && keepQuery && state.browse.searchQuery) {
      document.getElementById("chkBrowseCurrentDirOnly").checked = false;
      state.browse.searchMode = true;
    } else if (!keepQuery || prevAccount === accountTag) {
      state.browse.searchMode = false;
      document.getElementById("btnBrowseClearSearch").classList.add("hidden");
    }

    renderBrowseSidebar();
    renderBreadcrumbs();
    if (!skipHash) syncUrlHash(false);

    if (state.browse.searchMode && state.browse.searchQuery) {
      await loadBrowseSearch(true);
    } else {
      await loadBrowseTree(true);
    }
  }

  async function loadBrowseTree(reset) {
    if (!state.browse.accountTag) return;
    if (reset) {
      state.browse.offset = 0;
      state.browse.items = [];
    }
    const qs = new URLSearchParams({
      account_tag: state.browse.accountTag,
      path: state.browse.path,
      limit: "200",
      offset: String(state.browse.offset),
    });
    const data = await apiFetch("/api/tree?" + qs.toString());
    state.browse.searchMode = false;
    state.browse.total = data.total || 0;
    state.browse.hasMore = Boolean(data.has_more);
    state.browse.items = reset ? data.items : state.browse.items.concat(data.items || []);
    state.browse.offset = state.browse.items.length;
    document.getElementById("btnBrowseClearSearch").classList.add("hidden");
    renderBrowseRows();
  }

  async function loadBrowseSearch(reset) {
    if (!state.browse.accountTag) return;
    const q = document.getElementById("browseSearchInput").value.trim();
    state.browse.searchQuery = q;
    if (!q) {
      await loadBrowseTree(true);
      return;
    }
    if (reset) {
      state.browse.offset = 0;
      state.browse.items = [];
    }
    const curDirOnly = document.getElementById("chkBrowseCurrentDirOnly").checked;
    const qs = new URLSearchParams({
      q: q,
      account_tag: state.browse.accountTag,
      limit: "100",
      offset: String(state.browse.offset),
    });
    if (curDirOnly && state.browse.path) {
      qs.set("path_prefix", state.browse.path);
    }

    const data = await apiFetch("/api/search?" + qs.toString());
    state.browse.searchMode = true;
    state.browse.total = data.total || 0;
    state.browse.hasMore = Boolean(data.has_more);
    state.browse.items = reset ? data.items : state.browse.items.concat(data.items || []);
    state.browse.offset = state.browse.items.length;
    document.getElementById("btnBrowseClearSearch").classList.remove("hidden");
    syncUrlHash(true);
    renderBrowseRows();
  }

  function renderBrowseRows() {
    const tbody = document.getElementById("browseRows");
    const meta = document.getElementById("browseMetaBar");
    const pager = document.getElementById("browsePager");

    if (state.browse.searchMode) {
      const scopeHint = document.getElementById("chkBrowseCurrentDirOnly").checked
        ? "限定目录：" + state.browse.path
        : "整个账号";
      meta.textContent =
        "号内搜索“" +
        state.browse.searchQuery +
        "”（" +
        scopeHint +
        "）：共 " +
        state.browse.total +
        " 条，已加载 " +
        state.browse.items.length +
        " 条";
    } else {
      meta.textContent =
        "当前目录：" +
        state.browse.path +
        " · 共 " +
        state.browse.total +
        " 项，已加载 " +
        state.browse.items.length +
        " 项";
    }

    pager.classList.toggle("hidden", !state.browse.hasMore);

    if (state.browse.items.length === 0) {
      tbody.innerHTML = '<tr><td colspan="4" class="empty-cell">当前目录下暂无已索引条目</td></tr>';
      return;
    }

    tbody.innerHTML = state.browse.items
      .map(function (it) {
        const badgeHtml = U.renderTypeBadge(it.file_name, it.is_dir);
        const nameCell = it.is_dir
          ? '<button type="button" class="entry-name-btn js-open-dir" data-path="' +
            U.escapeHtml(it.full_path) +
            '">' +
            badgeHtml +
            U.escapeHtml(it.file_name) +
            "</button>"
          : badgeHtml + "<span>" + U.escapeHtml(it.file_name) + "</span>";

        const subPathHtml = state.browse.searchMode
          ? '<span class="sub-path">' + U.escapeHtml(it.full_path) + "</span>"
          : "";

        const locateBtn = state.browse.searchMode
          ? '<button type="button" class="btn btn-ghost btn-sm js-locate-dir" data-account="' +
            U.escapeHtml(it.account_tag) +
            '" data-path="' +
            U.escapeHtml(it.is_dir ? it.full_path : it.parent_path || U.getParentPath(it.full_path)) +
            '">定位目录</button>'
          : "";

        return (
          "<tr>" +
          "<td>" + nameCell + subPathHtml + "</td>" +
          '<td class="col-size">' + (it.is_dir ? "-" : U.escapeHtml(U.formatBytes(it.size))) + "</td>" +
          '<td class="col-time">' + U.escapeHtml(U.formatDateTime(it.modified_at)) + "</td>" +
          '<td class="col-actions"><div class="row-actions">' +
          locateBtn +
          '<button type="button" class="btn btn-ghost btn-sm js-copy-path" data-path="' +
          U.escapeHtml(it.full_path) +
          '">复制路径</button>' +
          '<button type="button" class="btn btn-ghost btn-sm js-copy-url" data-url="' +
          U.escapeHtml(it.alist_url) +
          '">复制链接</button>' +
          '<a class="btn btn-secondary btn-sm" href="' +
          U.escapeHtml(it.alist_url) +
          '" target="_blank" rel="noopener noreferrer">AList</a>' +
          "</div></td>" +
          "</tr>"
        );
      })
      .join("");
  }

  // ---------------------------------------------------------------------------
  // 3. Global Search
  // ---------------------------------------------------------------------------
  async function loadGlobalSearch(reset) {
    if (reset) {
      state.search.q = document.getElementById("searchQueryInput").value.trim();
      state.search.platform = document.getElementById("searchPlatformSelect").value;
      state.search.accountTag = document.getElementById("searchAccountSelect").value;
      state.search.entryType = document.getElementById("searchTypeSelect").value;
      state.search.category = document.getElementById("searchCategorySelect").value;
      state.search.pathPrefix = document.getElementById("searchPrefixInput").value.trim();
      state.search.offset = 0;
      state.search.items = [];
      syncUrlHash(true);
    }

    const qs = new URLSearchParams({
      q: state.search.q,
      platform: state.search.platform,
      account_tag: state.search.accountTag,
      entry_type: state.search.entryType,
      category: state.search.category,
      path_prefix: state.search.pathPrefix,
      limit: "100",
      offset: String(state.search.offset),
    });

    const data = await apiFetch("/api/search?" + qs.toString());
    state.search.total = data.total || 0;
    state.search.hasMore = Boolean(data.has_more);
    state.search.items = reset ? data.items : state.search.items.concat(data.items || []);
    state.search.offset = state.search.items.length;
    renderSearchRows();
  }

  function renderSearchRows() {
    const tbody = document.getElementById("searchRows");
    const meta = document.getElementById("searchMetaBar");
    const pager = document.getElementById("searchPager");

    meta.textContent =
      "命中 " + state.search.total + " 条结果，已加载 " + state.search.items.length + " 条";
    pager.classList.toggle("hidden", !state.search.hasMore);

    if (state.search.items.length === 0) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty-cell">未找到匹配条目</td></tr>';
      return;
    }

    tbody.innerHTML = state.search.items
      .map(function (it) {
        const badgeHtml = U.renderTypeBadge(it.file_name, it.is_dir);
        const targetDir = it.is_dir
          ? it.full_path
          : it.parent_path || U.getParentPath(it.full_path);

        return (
          "<tr>" +
          "<td>" +
          badgeHtml +
          "<strong>" +
          U.escapeHtml(it.file_name) +
          '</strong><span class="sub-path">' +
          U.escapeHtml(it.full_path) +
          "</span></td>" +
          '<td class="col-account"><span class="badge badge-neutral">' +
          U.escapeHtml(it.platform) +
          "</span> " +
          U.escapeHtml(it.account_tag) +
          "</td>" +
          '<td class="col-size">' +
          (it.is_dir ? "-" : U.escapeHtml(U.formatBytes(it.size))) +
          "</td>" +
          '<td class="col-time">' +
          U.escapeHtml(U.formatDateTime(it.modified_at)) +
          "</td>" +
          '<td class="col-actions"><div class="row-actions">' +
          '<button type="button" class="btn btn-ghost btn-sm js-locate-dir" data-account="' +
          U.escapeHtml(it.account_tag) +
          '" data-path="' +
          U.escapeHtml(targetDir) +
          '">定位目录</button>' +
          '<button type="button" class="btn btn-ghost btn-sm js-copy-path" data-path="' +
          U.escapeHtml(it.full_path) +
          '">复制路径</button>' +
          '<button type="button" class="btn btn-ghost btn-sm js-copy-url" data-url="' +
          U.escapeHtml(it.alist_url) +
          '">复制链接</button>' +
          '<a class="btn btn-secondary btn-sm" href="' +
          U.escapeHtml(it.alist_url) +
          '" target="_blank" rel="noopener noreferrer">AList</a>' +
          "</div></td>" +
          "</tr>"
        );
      })
      .join("");
  }

  // ---------------------------------------------------------------------------
  // 3.5 Analytics View (SVG Donut + Account Bar Chart + Largest Files Board)
  // ---------------------------------------------------------------------------
  async function loadAnalytics() {
    state.analytics.platform = document.getElementById("analyticsPlatformSelect").value;
    state.analytics.accountTag = document.getElementById("analyticsAccountSelect").value;
    state.analytics.category = document.getElementById("analyticsCategorySelect").value;
    state.analytics.topLimit = Number(document.getElementById("analyticsTopLimitSelect").value || 50);

    const qs = new URLSearchParams({
      platform: state.analytics.platform,
      account_tag: state.analytics.accountTag,
      category: state.analytics.category,
      top_limit: String(state.analytics.topLimit),
    });

    try {
      const data = await apiFetch("/api/analytics?" + qs.toString());
      state.analytics.data = data;
      state.analytics.loadedOnce = true;
      renderAnalytics(data);
    } catch (err) {
      showToast("加载资产分析失败：" + err.message, true);
    }
  }

  function renderAnalytics(data) {
    const summary = data.summary || { total_files: 0, total_size: 0, account_count: 0 };
    document.getElementById("analyticsSummaryChips").innerHTML =
      '<div class="summary-chip">覆盖账号<strong>' + summary.account_count + "</strong></div>" +
      '<div class="summary-chip">文件总数<strong>' + (summary.total_files || 0).toLocaleString() + "</strong></div>" +
      '<div class="summary-chip">文件总容量<strong>' + U.escapeHtml(U.formatBytes(summary.total_size)) + "</strong></div>";

    renderCategoryDonut(data.by_category || [], summary.total_size || 0);
    renderAccountBars(data.by_account || []);
    renderTopExtensions(data.top_extensions || []);
    renderLargeFilesTable(data.largest_files || []);
  }

  function renderCategoryDonut(categories, totalSize) {
    const box = document.getElementById("categoryChartBox");
    const nonEmpty = categories.filter(function (c) {
      return c.file_count > 0 || c.total_size > 0;
    });

    if (nonEmpty.length === 0) {
      box.innerHTML = '<div class="empty-state">暂无可统计的文件数据</div>';
      return;
    }

    const r = 64;
    const circ = 2 * Math.PI * r;
    let offset = 0;

    const circles = nonEmpty
      .map(function (c) {
        const frac = totalSize > 0 ? c.total_size / totalSize : 0;
        const dash = Math.max(frac > 0 ? 2 : 0, frac * circ);
        const color = (U.CATEGORY_COLORS && U.CATEGORY_COLORS[c.category]) || "#64748b";
        const el =
          '<circle cx="85" cy="85" r="' +
          r +
          '" fill="transparent" stroke="' +
          color +
          '" stroke-width="24" stroke-dasharray="' +
          dash.toFixed(2) +
          " " +
          circ.toFixed(2) +
          '" stroke-dashoffset="' +
          (-offset).toFixed(2) +
          '" transform="rotate(-90 85 85)"></circle>';
        offset += dash;
        return el;
      })
      .join("");

    const legend = nonEmpty
      .map(function (c) {
        const color = (U.CATEGORY_COLORS && U.CATEGORY_COLORS[c.category]) || "#64748b";
        const active = state.analytics.category === c.category ? " active" : "";
        return (
          '<button type="button" class="legend-row js-analytics-cat' +
          active +
          '" data-category="' +
          U.escapeHtml(c.category) +
          '">' +
          '<span class="legend-left"><span class="legend-dot" style="background:' +
          color +
          '"></span><span>' +
          U.escapeHtml(c.label) +
          " (" +
          c.file_count.toLocaleString() +
          ")</span></span>" +
          '<span class="legend-right"><strong>' +
          U.escapeHtml(U.formatBytes(c.total_size)) +
          "</strong>" +
          c.share_pct +
          "%</span>" +
          "</button>"
        );
      })
      .join("");

    box.innerHTML =
      '<div class="donut-svg-wrap">' +
      '<svg width="170" height="170" viewBox="0 0 170 170" aria-label="文件类型占比环形图">' +
      '<circle cx="85" cy="85" r="' + r + '" fill="transparent" stroke="var(--surface-alt)" stroke-width="24"></circle>' +
      circles +
      "</svg>" +
      '<div class="donut-center"><div class="donut-center-val">' +
      U.escapeHtml(U.formatBytes(totalSize)) +
      '</div><div class="donut-center-lbl">总容量</div></div>' +
      "</div>" +
      '<div class="donut-legend">' +
      legend +
      "</div>";
  }

  function renderAccountBars(accounts) {
    const box = document.getElementById("accountChartBox");
    if (!accounts.length) {
      box.innerHTML = '<div class="empty-state">暂无账号容量数据</div>';
      return;
    }
    const maxSize = Math.max.apply(
      null,
      accounts.map(function (a) {
        return a.total_size || 0;
      })
    );

    box.innerHTML = accounts
      .map(function (a) {
        const pctWidth = maxSize > 0 ? Math.max(2, Math.round((a.total_size / maxSize) * 100)) : 0;
        return (
          '<div class="bar-item">' +
          '<div class="bar-item-head">' +
          '<span><strong>' +
          U.escapeHtml(a.display_name) +
          '</strong> <span class="badge badge-neutral">' +
          U.escapeHtml(a.platform) +
          "</span></span>" +
          '<span class="muted">' +
          (a.file_count || 0).toLocaleString() +
          " 文件 · <strong>" +
          U.escapeHtml(U.formatBytes(a.total_size)) +
          "</strong> (" +
          a.share_pct +
          "%)</span>" +
          "</div>" +
          '<div class="bar-track"><div class="bar-fill" style="width:' +
          pctWidth +
          '%"></div></div>' +
          "</div>"
        );
      })
      .join("");
  }

  function renderTopExtensions(exts) {
    const box = document.getElementById("topExtensionsBox");
    if (!exts.length) {
      box.innerHTML = '<span class="muted">暂无扩展名统计</span>';
      return;
    }
    box.innerHTML = exts
      .map(function (e) {
        const color = (U.CATEGORY_COLORS && U.CATEGORY_COLORS[e.category]) || "#64748b";
        return (
          '<span class="ext-chip">' +
          '<span class="legend-dot" style="background:' +
          color +
          '"></span><strong>.' +
          U.escapeHtml(e.ext) +
          "</strong><span>" +
          U.escapeHtml(U.formatBytes(e.total_size)) +
          "</span><span class=\"muted\">(" +
          e.file_count +
          ")</span></span>"
        );
      })
      .join("");
  }

  function renderLargeFilesTable(files) {
    const tbody = document.getElementById("analyticsLargeRows");
    const meta = document.getElementById("largeFilesMeta");
    meta.textContent = "展示前 " + files.length + " 个最大文件";

    if (!files.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">当前筛选条件下暂无文件</td></tr>';
      return;
    }

    const maxBytes = files[0].size || 1;
    tbody.innerHTML = files
      .map(function (it) {
        const badgeHtml = U.renderTypeBadge(it.file_name, false);
        const relWidth = Math.max(3, Math.round((it.size / maxBytes) * 100));
        const targetDir = it.parent_path || U.getParentPath(it.full_path);

        return (
          "<tr>" +
          '<td class="col-rank">#' +
          it.rank +
          "</td>" +
          "<td>" +
          badgeHtml +
          "<strong>" +
          U.escapeHtml(it.file_name) +
          '</strong><span class="sub-path">' +
          U.escapeHtml(it.full_path) +
          "</span></td>" +
          '<td class="col-account"><span class="badge badge-neutral">' +
          U.escapeHtml(it.platform) +
          "</span> " +
          U.escapeHtml(it.account_tag) +
          "</td>" +
          '<td class="col-size-bar"><strong>' +
          U.escapeHtml(U.formatBytes(it.size)) +
          '</strong><div class="size-mini-bar"><div class="size-mini-fill" style="width:' +
          relWidth +
          '%"></div></div></td>' +
          '<td class="col-time">' +
          U.escapeHtml(U.formatDateTime(it.modified_at)) +
          "</td>" +
          '<td class="col-actions-wide"><div class="row-actions">' +
          '<button type="button" class="btn btn-ghost btn-sm js-locate-dir" data-account="' +
          U.escapeHtml(it.account_tag) +
          '" data-path="' +
          U.escapeHtml(targetDir) +
          '">定位目录</button>' +
          '<button type="button" class="btn btn-ghost btn-sm js-copy-path" data-path="' +
          U.escapeHtml(it.full_path) +
          '">复制路径</button>' +
          '<button type="button" class="btn btn-ghost btn-sm js-copy-url" data-url="' +
          U.escapeHtml(it.alist_url) +
          '">复制链接</button>' +
          '<a class="btn btn-secondary btn-sm" href="' +
          U.escapeHtml(it.alist_url) +
          '" target="_blank" rel="noopener noreferrer">AList</a>' +
          "</div></td>" +
          "</tr>"
        );
      })
      .join("");
  }

  // ---------------------------------------------------------------------------
  // 4. Duplicates View + Retention Hints + Safe CSV Export
  // ---------------------------------------------------------------------------
  function buildDupExportQuery() {
    return new URLSearchParams({
      min_size: String(state.dup.minSize),
      platform: state.dup.platform,
      scope: state.dup.scope,
      q: state.dup.q,
      exclude_noise: state.dup.excludeNoise ? "true" : "false",
    }).toString();
  }

  async function loadDuplicates(reset) {
    if (reset) {
      state.dup.minSize = Number(document.getElementById("dupMinSizeSelect").value || 0);
      state.dup.platform = document.getElementById("dupPlatformSelect").value;
      state.dup.scope = document.getElementById("dupScopeSelect").value;
      state.dup.q = document.getElementById("dupQueryInput").value.trim();
      state.dup.excludeNoise = document.getElementById("chkDupExcludeNoise").checked;
      state.dup.olderOnly = document.getElementById("chkDupOlderOnly").checked;
      state.dup.offset = 0;
      state.dup.groups = [];
      state.dup.expandedKeys.clear();
      syncUrlHash(true);
    }

    const qs = new URLSearchParams({
      min_size: String(state.dup.minSize),
      platform: state.dup.platform,
      scope: state.dup.scope,
      q: state.dup.q,
      exclude_noise: state.dup.excludeNoise ? "true" : "false",
      limit: "100",
      offset: String(state.dup.offset),
    });

    const data = await apiFetch("/api/duplicates?" + qs.toString());
    state.dup.loadedOnce = true;
    state.dup.totalGroups = data.total_groups || 0;
    state.dup.hasMore = Boolean(data.has_more);
    state.dup.groups = reset ? data.groups : state.dup.groups.concat(data.groups || []);
    state.dup.offset = state.dup.groups.length;

    document.getElementById("lnkDupExportStreamCsv").href =
      "/api/duplicates/export.csv?" + buildDupExportQuery();
    renderDuplicates();
  }

  function dupGroupKey(group) {
    return group.file_name + "\u0000" + String(group.size);
  }

  function renderRetentionBadge(hint) {
    if (hint === "keep_latest") {
      return '<span class="badge badge-ok">最新（参考保留）</span>';
    }
    if (hint === "review_candidate") {
      return '<span class="badge badge-warn">较旧副本（建议核查）</span>';
    }
    return '<span class="badge badge-neutral">时间缺失</span>';
  }

  function renderDuplicates() {
    const listEl = document.getElementById("dupList");
    const metaEl = document.getElementById("dupMetaBar");
    const pagerEl = document.getElementById("dupPager");

    const loadedRedundant = state.dup.groups.reduce(function (sum, g) {
      return sum + (g.redundant_bytes || 0);
    }, 0);

    metaEl.textContent =
      "共检出 " +
      state.dup.totalGroups +
      " 组重复，当前已加载 " +
      state.dup.groups.length +
      " 组（已加载冗余约 " +
      U.formatBytes(loadedRedundant) +
      "）";
    pagerEl.classList.toggle("hidden", !state.dup.hasMore);

    if (state.dup.groups.length === 0) {
      listEl.innerHTML = '<div class="empty-state">当前筛选条件下未发现重复文件</div>';
      return;
    }

    const olderOnly = state.dup.olderOnly;

    listEl.innerHTML = state.dup.groups
      .map(function (group) {
        const key = dupGroupKey(group);
        const isExpanded = state.dup.expandedKeys.has(key);
        const annotated = U.annotateCopiesWithRetention(group.copies || []);

        const visibleCopies =
          olderOnly && !isExpanded
            ? annotated.filter(function (c) {
                return c.retention_hint !== "keep_latest";
              })
            : annotated;

        const hiddenLatestCount = annotated.length - visibleCopies.length;
        const toggleBtn =
          olderOnly && hiddenLatestCount > 0
            ? '<button type="button" class="btn btn-ghost btn-sm js-dup-toggle" data-group-key="' +
              U.escapeHtml(key) +
              '">' +
              (isExpanded ? "收起参照" : "展开全部（含 " + hiddenLatestCount + " 条最新）") +
              "</button>"
            : olderOnly && isExpanded
            ? '<button type="button" class="btn btn-ghost btn-sm js-dup-toggle" data-group-key="' +
              U.escapeHtml(key) +
              '">收起参照</button>'
            : "";

        const copiesHtml = visibleCopies
          .map(function (c) {
            const targetDir = c.parent_path || U.getParentPath(c.full_path);
            return (
              '<div class="dup-copy-row">' +
              '<div class="dup-copy-info">' +
              '<div class="dup-copy-top">' +
              renderRetentionBadge(c.retention_hint) +
              '<span class="badge badge-neutral">' +
              U.escapeHtml(c.platform) +
              " / " +
              U.escapeHtml(c.account_tag) +
              "</span>" +
              '<span class="muted">修改时间：' +
              U.escapeHtml(U.formatDateTime(c.modified_at)) +
              "</span>" +
              "</div>" +
              '<span class="sub-path">' +
              U.escapeHtml(c.full_path) +
              "</span>" +
              "</div>" +
              '<div class="row-actions">' +
              '<button type="button" class="btn btn-ghost btn-sm js-locate-dir" data-account="' +
              U.escapeHtml(c.account_tag) +
              '" data-path="' +
              U.escapeHtml(targetDir) +
              '">定位目录</button>' +
              '<button type="button" class="btn btn-ghost btn-sm js-copy-path" data-path="' +
              U.escapeHtml(c.full_path) +
              '">复制路径</button>' +
              '<button type="button" class="btn btn-ghost btn-sm js-copy-url" data-url="' +
              U.escapeHtml(c.alist_url) +
              '">复制链接</button>' +
              '<a class="btn btn-secondary btn-sm" href="' +
              U.escapeHtml(c.alist_url) +
              '" target="_blank" rel="noopener noreferrer">AList</a>' +
              "</div>" +
              "</div>"
            );
          })
          .join("");

        return (
          '<article class="dup-card">' +
          '<div class="dup-card-head">' +
          '<div class="dup-file-title">' +
          U.renderTypeBadge(group.file_name, false) +
          U.escapeHtml(group.file_name) +
          "</div>" +
          '<div class="dup-card-metrics">' +
          '<span class="badge badge-neutral">单份 ' +
          U.escapeHtml(U.formatBytes(group.size)) +
          "</span>" +
          '<span class="badge badge-info">' +
          group.copy_count +
          " 份 / " +
          group.account_count +
          " 账号</span>" +
          '<span class="badge badge-warn">冗余 ' +
          U.escapeHtml(U.formatBytes(group.redundant_bytes)) +
          "</span>" +
          toggleBtn +
          "</div>" +
          "</div>" +
          '<div class="dup-copies">' +
          (copiesHtml || '<div class="muted" style="padding:8px 0;">该组均为最新或时间并列</div>') +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function exportClientDuplicatesCsv() {
    if (state.dup.groups.length === 0) {
      showToast("当前没有可导出的重复文件分组", true);
      return;
    }
    const csvContent = U.buildDuplicatesCsv(state.dup.groups);
    const blob = new Blob([csvContent], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "duplicates_loaded_" + state.dup.groups.length + "_groups.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);

    if (state.dup.hasMore) {
      showToast(
        "已导出当前已加载的 " +
          state.dup.groups.length +
          " 组（如需全部 " +
          state.dup.totalGroups +
          " 组，请点击“流式导出全量 CSV”）"
      );
    } else {
      showToast("已导出 " + state.dup.groups.length + " 组重复明细 CSV");
    }
  }

  // ---------------------------------------------------------------------------
  // 5. Gateway & Account Settings View (Hot-Reloadable)
  // ---------------------------------------------------------------------------
  function updateAlistManageLinks(manageUrl) {
    const url = manageUrl || "http://127.0.0.1:5244/@manage/storages";
    const topLnk = document.getElementById("lnkOpenAlistManageTop");
    const cardLnk = document.getElementById("lnkOpenAlistManage");
    if (topLnk) topLnk.href = url;
    if (cardLnk) cardLnk.href = url;
  }

  async function loadSettingsView() {
    try {
      const [gw, cfg, sch, upd] = await Promise.all([
        apiFetch("/api/settings/gateway"),
        apiFetch("/api/settings/accounts"),
        apiFetch("/api/settings/scheduler"),
        apiFetch("/api/updater/status"),
      ]);
      state.settings.loadedOnce = true;
      state.settings.gateway = gw;
      state.settings.configuredAccounts = cfg.accounts || [];
      state.settings.scheduler = sch;
      renderGatewayForm(gw);
      renderConfiguredAccountsTable();
      renderSchedulerForm(sch);
      renderUpdaterUI(upd, true);
    } catch (err) {
      showToast("加载配置失败：" + err.message, true);
    }
  }

  // ---------------------------------------------------------------------------
  // In-App Software Updater
  // ---------------------------------------------------------------------------
  function stopUpdaterPolling() {
    if (state.updater.pollTimer) {
      clearTimeout(state.updater.pollTimer);
      state.updater.pollTimer = null;
    }
  }

  function renderUpdaterUI(data, syncInputs) {
    if (!data) return;
    state.updater.data = data;

    const verBadge = document.getElementById("updCurrentVerBadge");
    if (verBadge) verBadge.textContent = "v" + (data.current_version || "-");

    if (syncInputs) {
      const urlInput = document.getElementById("updManifestUrl");
      const mirrorInput = document.getElementById("updMirrorPrefix");
      const autoChk = document.getElementById("updAutoCheck");
      if (urlInput) urlInput.value = data.manifest_url || "";
      if (mirrorInput) mirrorInput.value = data.mirror_prefix || "";
      if (autoChk) autoChk.checked = Boolean(data.auto_check);
    }

    const topBadge = document.getElementById("btnTopUpdateBadge");
    const openModalBtn = document.getElementById("btnOpenUpdateModal");
    if (data.has_update && data.release) {
      if (topBadge) {
        topBadge.textContent = "新版本 v" + data.release.version;
        topBadge.classList.remove("hidden");
      }
      if (openModalBtn) openModalBtn.classList.remove("hidden");
    } else {
      if (topBadge) topBadge.classList.add("hidden");
      if (openModalBtn) openModalBtn.classList.add("hidden");
    }

    const statusText = document.getElementById("updaterStatusText");
    if (statusText) {
      const parts = [];
      if (data.message) parts.push(data.message);
      if (data.last_checked_at) parts.push("上次检查：" + U.formatDateTime(data.last_checked_at));
      statusText.textContent = parts.join(" · ");
    }

    // Update modal content if present
    const rel = data.release;
    const titleEl = document.getElementById("updateModalTitle");
    const subEl = document.getElementById("updateModalSubtitle");
    const notesEl = document.getElementById("updateReleaseNotes");
    const progWrap = document.getElementById("updateProgressWrap");
    const progFill = document.getElementById("updateProgressFill");
    const progText = document.getElementById("updateProgressText");
    const msgBox = document.getElementById("updateModalMessage");
    const btnStart = document.getElementById("btnUpdateStartDownload");
    const btnCancel = document.getElementById("btnUpdateCancelDownload");
    const btnApply = document.getElementById("btnUpdateApplyNow");

    if (rel && titleEl && subEl && notesEl) {
      titleEl.textContent = "发现新版本 v" + rel.version;
      const sizeTxt = rel.size_bytes ? " · 体积约 " + U.formatBytes(rel.size_bytes) : "";
      subEl.textContent = "当前版本 v" + data.current_version + " → 最新版本 v" + rel.version + sizeTxt;
      notesEl.textContent = rel.release_notes || "本次更新包含功能优化与稳定性修复。";
    }

    const st = data.status || "idle";
    if (progWrap && progFill && progText) {
      if (st === "downloading" || st === "verifying" || st === "ready") {
        progWrap.classList.remove("hidden");
        const pct = Number(data.percent || 0);
        progFill.style.width = Math.max(0, Math.min(100, pct)) + "%";
        if (st === "downloading") {
          const speedTxt = data.speed_bps ? " · " + U.formatBytes(data.speed_bps) + "/s" : "";
          const totalTxt = data.total_bytes ? " / " + U.formatBytes(data.total_bytes) : "";
          progText.textContent =
            "下载中：" + pct.toFixed(1) + "%（" + U.formatBytes(data.downloaded_bytes) + totalTxt + speedTxt + "）";
        } else if (st === "verifying") {
          progText.textContent = "下载完成，正在校验 SHA-256 完整性…";
        } else {
          progText.textContent = "已下载并通过 SHA-256 校验，可立即安装。";
        }
      } else {
        progWrap.classList.add("hidden");
      }
    }

    if (msgBox) {
      if (st === "error" || st === "installing") {
        msgBox.className = "test-result-box " + (st === "error" ? "result-error" : "result-ok");
        msgBox.textContent = data.message || "";
        msgBox.classList.remove("hidden");
      } else {
        msgBox.classList.add("hidden");
      }
    }

    if (btnStart && btnCancel && btnApply) {
      const downloading = st === "downloading" || st === "verifying";
      const ready = st === "ready";
      const installing = st === "installing";
      btnStart.classList.toggle("hidden", downloading || ready || installing);
      btnCancel.classList.toggle("hidden", !downloading);
      btnApply.classList.toggle("hidden", !ready);
      btnApply.disabled = installing;
    }
  }

  function openUpdateModal() {
    const modal = document.getElementById("updateModal");
    if (modal) {
      if (state.updater.data) renderUpdaterUI(state.updater.data, false);
      modal.classList.remove("hidden");
    }
  }

  function closeUpdateModal() {
    const modal = document.getElementById("updateModal");
    if (modal) modal.classList.add("hidden");
  }

  async function checkForUpdate(silent) {
    const btn = document.getElementById("btnCheckUpdate");
    if (!silent && btn) {
      btn.disabled = true;
      btn.textContent = "检查中…";
    }
    try {
      const data = await apiFetch("/api/updater/check", { method: "POST" });
      renderUpdaterUI(data, false);
      if (!silent) {
        if (data.status === "error") {
          showToast(data.message || "检查更新失败", true);
        } else if (data.has_update) {
          openUpdateModal();
        } else {
          showToast(data.message || "当前已是最新版本");
        }
      }
    } catch (err) {
      if (!silent) showToast("检查更新失败：" + err.message, true);
    } finally {
      if (!silent && btn) {
        btn.disabled = false;
        btn.textContent = "检查更新";
      }
    }
  }

  async function saveUpdaterConfig() {
    const payload = {
      manifest_url: document.getElementById("updManifestUrl").value.trim(),
      mirror_prefix: document.getElementById("updMirrorPrefix").value.trim(),
      auto_check: document.getElementById("updAutoCheck").checked,
    };
    try {
      const data = await apiFetch("/api/updater/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      renderUpdaterUI(data, true);
      showToast("更新源配置已保存");
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function pollUpdaterProgress() {
    stopUpdaterPolling();
    try {
      const data = await apiFetch("/api/updater/status");
      renderUpdaterUI(data, false);
      if (data.status === "downloading" || data.status === "verifying") {
        state.updater.pollTimer = setTimeout(pollUpdaterProgress, 400);
      }
    } catch (_err) {
      // ignore transient polling error
    }
  }

  async function startUpdateDownload() {
    try {
      const data = await apiFetch("/api/updater/download", { method: "POST" });
      renderUpdaterUI(data, false);
      if (data.status === "downloading" || data.status === "verifying") {
        state.updater.pollTimer = setTimeout(pollUpdaterProgress, 350);
      }
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function cancelUpdateDownload() {
    stopUpdaterPolling();
    try {
      const data = await apiFetch("/api/updater/cancel", { method: "POST" });
      renderUpdaterUI(data, false);
      showToast("已取消下载");
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function applyDownloadedUpdate() {
    if (state.scanStatus && state.scanStatus.has_active_jobs) {
      const ok = window.confirm(
        "当前有账号正在扫描，升级会先暂停扫描并重启软件（重启后可断点续传）。确认现在升级吗？"
      );
      if (!ok) return;
    }
    try {
      const res = await apiFetch("/api/updater/apply", { method: "POST" });
      showToast(res.message || "正在启动更新…");
      const status = await apiFetch("/api/updater/status");
      renderUpdaterUI(status, false);
    } catch (err) {
      showToast(err.message, true);
    }
  }

  function syncSchedulerFieldVisibility() {
    const mode = document.getElementById("schType").value;
    document.getElementById("schIntervalWrap").classList.toggle("hidden", mode !== "interval");
    document.getElementById("schWeekdayWrap").classList.toggle("hidden", mode !== "weekly");
    document.getElementById("schTimeWrap").classList.toggle("hidden", mode === "interval");
  }

  function renderSchedulerForm(sch) {
    if (!sch) return;
    document.getElementById("schEnabled").checked = Boolean(sch.enabled);
    document.getElementById("schForceRefresh").checked = Boolean(sch.force_refresh);
    document.getElementById("schType").value = sch.schedule_type || "daily";
    document.getElementById("schIntervalHours").value = String(sch.interval_hours || 24);
    document.getElementById("schWeekday").value = String(sch.weekday || 0);
    document.getElementById("schDailyTime").value = sch.daily_time || "03:00";
    syncSchedulerFieldVisibility();

    const parts = [];
    if (sch.enabled && sch.next_run_at) {
      parts.push("下次预计执行：" + sch.next_run_at);
    } else {
      parts.push("当前未启用定时重扫");
    }
    if (sch.last_run_at) {
      parts.push(
        "上次执行：" +
          U.formatDateTime(sch.last_run_at) +
          (sch.last_summary ? " (" + sch.last_summary + ")" : "")
      );
    }
    document.getElementById("schedulerStatusText").textContent = parts.join(" · ");
  }

  async function saveSchedulerSettings() {
    const payload = {
      enabled: document.getElementById("schEnabled").checked,
      schedule_type: document.getElementById("schType").value,
      interval_hours: Number(document.getElementById("schIntervalHours").value || 24),
      daily_time: document.getElementById("schDailyTime").value || "03:00",
      weekday: Number(document.getElementById("schWeekday").value || 0),
      force_refresh: document.getElementById("schForceRefresh").checked,
      account_tags: [],
    };
    try {
      const res = await apiFetch("/api/settings/scheduler", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.settings.scheduler = res;
      renderSchedulerForm(res);
      showToast("定时重扫配置已保存并热生效");
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function triggerSchedulerRunNow() {
    try {
      await apiFetch("/api/settings/scheduler/run-now", { method: "POST" });
      showToast("已触发一次定时增量重扫");
      state.wasActiveJobs = true;
      await pollScanStatus();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  function renderGatewayForm(gw) {
    if (!gw) return;
    document.getElementById("gwBaseUrl").value = gw.alist_base_url || "";
    document.getElementById("gwUsername").value = gw.alist_username || "";
    document.getElementById("gwPassword").value = "";
    document.getElementById("gwToken").value = "";
    document.getElementById("chkGwClearPassword").checked = false;
    document.getElementById("chkGwClearToken").checked = false;

    const pwdBadge = document.getElementById("gwPasswordStatus");
    pwdBadge.className = "badge " + (gw.has_password ? "badge-ok" : "badge-neutral");
    pwdBadge.textContent = gw.has_password ? "已配置" : "未设置";

    const tokBadge = document.getElementById("gwTokenStatus");
    tokBadge.className = "badge " + (gw.has_token ? "badge-ok" : "badge-neutral");
    tokBadge.textContent = gw.has_token ? "已配置" : "未设置";

    updateAlistManageLinks(gw.alist_manage_url);
  }

  function collectGatewayFormPayload() {
    const pwdVal = document.getElementById("gwPassword").value;
    const tokVal = document.getElementById("gwToken").value.trim();
    return {
      alist_base_url: document.getElementById("gwBaseUrl").value.trim(),
      alist_username: document.getElementById("gwUsername").value.trim(),
      alist_password: pwdVal ? pwdVal : null,
      alist_token: tokVal ? tokVal : null,
      clear_password: document.getElementById("chkGwClearPassword").checked,
      clear_token: document.getElementById("chkGwClearToken").checked,
    };
  }

  async function saveGatewaySettings() {
    const payload = collectGatewayFormPayload();
    try {
      const res = await apiFetch("/api/settings/gateway", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.settings.gateway = res;
      renderGatewayForm(res);
      showToast("AList 网关配置已保存并热生效");
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function testGatewayConnection() {
    const box = document.getElementById("gatewayTestResult");
    box.className = "test-result-box";
    box.textContent = "正在测试连接 AList 网关…";
    box.classList.remove("hidden");

    try {
      const payload = collectGatewayFormPayload();
      const res = await apiFetch("/api/settings/gateway/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        box.className = "test-result-box result-ok";
        box.textContent = "✓ " + (res.message || "连接成功");
      } else {
        box.className = "test-result-box result-error";
        box.textContent = "✕ 连接失败：" + (res.message || "未知错误");
      }
    } catch (err) {
      box.className = "test-result-box result-error";
      box.textContent = "✕ 请求失败：" + err.message;
    }
  }

  async function discoverAlistMounts() {
    const box = document.getElementById("discoveredMountsBox");
    const importBtn = document.getElementById("btnImportSelectedMounts");
    box.innerHTML = '<div class="muted">正在从 AList 读取已挂载网盘列表…</div>';
    importBtn.classList.add("hidden");

    try {
      const payload = collectGatewayFormPayload();
      const res = await apiFetch("/api/settings/alist/discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.settings.discoveredMounts = res.mounts || [];
      renderDiscoveredMounts();
    } catch (err) {
      state.settings.discoveredMounts = [];
      box.innerHTML =
        '<div class="test-result-box result-error">读取失败：' + U.escapeHtml(err.message) + "</div>";
    }
  }

  function renderDiscoveredMounts() {
    const box = document.getElementById("discoveredMountsBox");
    const importBtn = document.getElementById("btnImportSelectedMounts");
    const mounts = state.settings.discoveredMounts;

    if (!mounts.length) {
      box.innerHTML = '<div class="muted">未在 AList 中发现任何已挂载网盘目录，请先前往 AList 后台添加存储挂载。</div>';
      importBtn.classList.add("hidden");
      return;
    }

    importBtn.classList.remove("hidden");
    box.innerHTML =
      '<div class="discover-list">' +
      mounts
        .map(function (m, idx) {
          const checked = m.already_configured ? "" : " checked";
          const statusBadge = m.already_configured
            ? '<span class="badge badge-neutral">已配置</span>'
            : '<span class="badge badge-ok">待导入</span>';
          const driverBadge = m.driver
            ? '<span class="badge badge-info">' + U.escapeHtml(m.driver) + "</span>"
            : "";
          return (
            '<div class="discover-item">' +
            '<div class="discover-item-left">' +
            '<input type="checkbox" class="js-discover-check" data-idx="' +
            idx +
            '"' +
            checked +
            " />" +
            "<strong>" +
            U.escapeHtml(m.mount_path) +
            "</strong>" +
            '<span class="badge badge-neutral">' +
            U.escapeHtml(m.platform) +
            "</span>" +
            driverBadge +
            statusBadge +
            "</div>" +
            '<div class="muted">建议标识：<code>' +
            U.escapeHtml(m.suggested_tag) +
            "</code> · 显示名：" +
            U.escapeHtml(m.display_name) +
            "</div>" +
            "</div>"
          );
        })
        .join("") +
      "</div>";
  }

  async function importSelectedMounts() {
    const checks = Array.from(document.querySelectorAll(".js-discover-check:checked"));
    if (!checks.length) {
      showToast("请先勾选至少一个要导入的网盘", true);
      return;
    }
    const accounts = checks
      .map(function (chk) {
        const m = state.settings.discoveredMounts[Number(chk.dataset.idx)];
        if (!m) return null;
        return {
          tag: m.suggested_tag,
          platform: m.platform,
          display_name: m.display_name,
          root_path: m.mount_path,
          enabled: !m.disabled,
          max_depth: 12,
          exclude_paths: [],
        };
      })
      .filter(Boolean);

    try {
      const res = await apiFetch("/api/settings/accounts/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ accounts: accounts }),
      });
      showToast("成功导入 " + res.imported_count + " 个网盘账号（已热生效）");
      await loadAccounts();
      await loadSettingsView();
      await discoverAlistMounts();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  function renderConfiguredAccountsTable() {
    const tbody = document.getElementById("settingsAccountsRows");
    const list = state.settings.configuredAccounts || [];

    if (!list.length) {
      tbody.innerHTML =
        '<tr><td colspan="5" class="empty-cell">暂无已配置账号，可从 AList 自动发现或点击右上角手动新增</td></tr>';
      return;
    }

    tbody.innerHTML = list
      .map(function (acc) {
        const enabledBadge = acc.enabled
          ? '<span class="badge badge-ok">启用</span>'
          : '<span class="badge badge-neutral">已停用</span>';
        const exText =
          acc.exclude_paths && acc.exclude_paths.length
            ? '<span class="sub-path">排除：' + U.escapeHtml(acc.exclude_paths.join(", ")) + "</span>"
            : "";

        return (
          "<tr>" +
          "<td><strong>" +
          U.escapeHtml(acc.display_name) +
          '</strong><span class="sub-path">' +
          U.escapeHtml(acc.tag) +
          "</span></td>" +
          '<td><span class="badge badge-neutral">' +
          U.escapeHtml(acc.platform) +
          "</span></td>" +
          "<td><code>" +
          U.escapeHtml(acc.root_path) +
          "</code>" +
          exText +
          "</td>" +
          "<td>" +
          (acc.max_depth || 12) +
          " 层 · " +
          enabledBadge +
          "</td>" +
          '<td class="col-actions"><div class="row-actions">' +
          '<button type="button" class="btn btn-secondary btn-sm js-edit-account" data-tag="' +
          U.escapeHtml(acc.tag) +
          '">编辑</button>' +
          '<button type="button" class="btn btn-ghost btn-sm js-scan-account" data-tag="' +
          U.escapeHtml(acc.tag) +
          '">重扫</button>' +
          '<button type="button" class="btn btn-danger btn-sm js-delete-account" data-tag="' +
          U.escapeHtml(acc.tag) +
          '">删除</button>' +
          "</div></td>" +
          "</tr>"
        );
      })
      .join("");
  }

  function openAccountForm(existing) {
    const form = document.getElementById("accountEditForm");
    const title = document.getElementById("accountFormTitle");
    const tagInput = document.getElementById("accTag");

    if (existing) {
      title.textContent = "编辑账号：" + existing.tag;
      tagInput.value = existing.tag;
      tagInput.readOnly = true;
      document.getElementById("accDisplayName").value = existing.display_name || "";
      document.getElementById("accPlatform").value = existing.platform || "other";
      document.getElementById("accRootPath").value = existing.root_path || "";
      document.getElementById("accMaxDepth").value = String(existing.max_depth || 12);
      document.getElementById("accExcludePaths").value = (existing.exclude_paths || []).join("\n");
      document.getElementById("accEnabled").checked = existing.enabled !== false;
    } else {
      title.textContent = "新增网盘账号";
      tagInput.value = "";
      tagInput.readOnly = false;
      document.getElementById("accDisplayName").value = "";
      document.getElementById("accPlatform").value = "baidu";
      document.getElementById("accRootPath").value = "";
      document.getElementById("accMaxDepth").value = "12";
      document.getElementById("accExcludePaths").value = "";
      document.getElementById("accEnabled").checked = true;
    }

    form.classList.remove("hidden");
    form.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function closeAccountForm() {
    document.getElementById("accountEditForm").classList.add("hidden");
  }

  async function saveAccountForm() {
    const excludeRaw = document.getElementById("accExcludePaths").value || "";
    const excludePaths = excludeRaw
      .split(/\r?\n/)
      .map(function (s) {
        return s.trim();
      })
      .filter(Boolean);

    const payload = {
      tag: document.getElementById("accTag").value.trim(),
      display_name: document.getElementById("accDisplayName").value.trim(),
      platform: document.getElementById("accPlatform").value,
      root_path: document.getElementById("accRootPath").value.trim(),
      max_depth: Number(document.getElementById("accMaxDepth").value || 12),
      exclude_paths: excludePaths,
      enabled: document.getElementById("accEnabled").checked,
    };

    try {
      await apiFetch("/api/settings/accounts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      closeAccountForm();
      showToast("账号已保存至 accounts.json 并热生效：" + payload.tag);
      await loadAccounts();
      await loadSettingsView();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function deleteConfiguredAccount(tag) {
    const ok = window.confirm(
      "确认删除账号「" +
        tag +
        "」？\n将同步移除本地索引数据并清理后台网盘挂载配置（不会影响你云盘中的任何真实文件）。"
    );
    if (!ok) return;

    try {
      const res = await apiFetch(
        "/api/settings/accounts/" +
          encodeURIComponent(tag) +
          "?purge_data=true&delete_storage=true",
        { method: "DELETE" }
      );
      showToast("已删除账号 " + tag + "（清理 " + (res.purged_rows || 0) + " 条本地索引）");
      await loadAccounts();
      await loadSettingsView();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ---------------------------------------------------------------------------
  // 6. One-Click Add Cloud Drive Wizard Modal
  // ---------------------------------------------------------------------------
  function stopWizardPolling() {
    if (state.wizard.pollTimer) {
      clearTimeout(state.wizard.pollTimer);
      state.wizard.pollTimer = null;
    }
  }

  function setWizardStatus(text, kind) {
    const box = document.getElementById("wizardStatusBox");
    box.textContent = text;
    box.className =
      "test-result-box" +
      (kind === "ok" ? " result-ok" : kind === "error" ? " result-error" : "");
    box.classList.remove("hidden");
  }

  function openAddDriveModal() {
    stopWizardPolling();
    state.wizard.sessionId = "";
    document.getElementById("wizardManualCred").value = "";
    document.getElementById("wizardStatusBox").classList.add("hidden");
    document.getElementById("btnWizardStartAuto").disabled = false;
    document.getElementById("btnWizardCancelAuth").classList.add("hidden");
    document.getElementById("addDriveModal").classList.remove("hidden");
  }

  async function closeAddDriveModal() {
    stopWizardPolling();
    if (state.wizard.sessionId) {
      const sid = state.wizard.sessionId;
      state.wizard.sessionId = "";
      try {
        await apiFetch("/api/wizard/cancel/" + encodeURIComponent(sid), { method: "POST" });
      } catch (_e) {}
    }
    document.getElementById("addDriveModal").classList.add("hidden");
  }

  async function startWizardAutoAuth() {
    const startBtn = document.getElementById("btnWizardStartAuto");
    const cancelBtn = document.getElementById("btnWizardCancelAuth");
    startBtn.disabled = true;
    setWizardStatus("正在打开安全独立登录窗口…", "info");

    try {
      const res = await apiFetch("/api/wizard/start-auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          platform: state.wizard.platform,
          display_name: "",
          tag: "",
          auto_scan: true,
        }),
      });
      state.wizard.sessionId = res.session_id;
      cancelBtn.classList.remove("hidden");
      setWizardStatus(res.message || "请在弹出的窗口中完成扫码或登录授权…", "info");
      pollWizardSession();
    } catch (err) {
      startBtn.disabled = false;
      setWizardStatus("启动登录窗口失败：" + err.message, "error");
    }
  }

  async function pollWizardSession() {
    const sid = state.wizard.sessionId;
    if (!sid) return;
    try {
      const st = await apiFetch("/api/wizard/status/" + encodeURIComponent(sid));
      if (st.status === "waiting_login" || st.status === "mounting") {
        setWizardStatus(st.message, "info");
        state.wizard.pollTimer = setTimeout(pollWizardSession, 1000);
        return;
      }

      stopWizardPolling();
      state.wizard.sessionId = "";
      document.getElementById("btnWizardStartAuto").disabled = false;
      document.getElementById("btnWizardCancelAuth").classList.add("hidden");

      if (st.status === "done") {
        setWizardStatus("✓ " + st.message, "ok");
        showToast(st.message);
        state.wasActiveJobs = true;
        await loadAccounts();
        if (state.view === "settings") await loadSettingsView();
        await pollScanStatus();
        setTimeout(function () {
          document.getElementById("addDriveModal").classList.add("hidden");
        }, 1200);
      } else if (st.status === "cancelled") {
        setWizardStatus(st.message || "已取消登录", "info");
      } else {
        setWizardStatus("✕ " + (st.message || "添加失败"), "error");
      }
    } catch (err) {
      stopWizardPolling();
      state.wizard.sessionId = "";
      document.getElementById("btnWizardStartAuto").disabled = false;
      document.getElementById("btnWizardCancelAuth").classList.add("hidden");
      setWizardStatus("✕ 状态查询失败：" + err.message, "error");
    }
  }

  async function submitWizardManualMount() {
    const cred = document.getElementById("wizardManualCred").value.trim();
    if (!cred) {
      setWizardStatus("请先粘贴 Refresh Token 或 Cookie", "error");
      return;
    }
    setWizardStatus("正在后台自动挂载并校验连接状态…", "info");
    try {
      const res = await apiFetch("/api/wizard/mount-manual", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          platform: state.wizard.platform,
          display_name: "",
          tag: "",
          credential: cred,
          auto_scan: true,
        }),
      });
      const name = (res.account && res.account.display_name) || "";
      setWizardStatus("✓ 已自动挂载「" + name + "」并启动首次扫描！", "ok");
      showToast("已自动挂载「" + name + "」并开始扫描");
      state.wasActiveJobs = true;
      await loadAccounts();
      if (state.view === "settings") await loadSettingsView();
      await pollScanStatus();
      setTimeout(function () {
        document.getElementById("addDriveModal").classList.add("hidden");
      }, 1200);
    } catch (err) {
      setWizardStatus("✕ " + err.message, "error");
    }
  }

  // ---------------------------------------------------------------------------
  // Event Delegation & Initialization
  // ---------------------------------------------------------------------------
  function bindEvents() {
    document.getElementById("mainNav").addEventListener("click", function (ev) {
      const btn = ev.target.closest(".nav-tab");
      if (!btn) return;
      switchView(btn.dataset.view, false);
    });

    const themeBtn = document.getElementById("btnThemeToggle");
    if (themeBtn) {
      themeBtn.addEventListener("click", toggleTheme);
    }

    document.getElementById("btnGlobalRefresh").addEventListener("click", async function () {
      try {
        state.snapshots = {};
        await loadAccounts();
        await pollScanStatus();
        if (state.view === "browse" && state.browse.accountTag) {
          await loadBrowseTree(true);
        } else if (state.view === "analytics") {
          await loadAnalytics();
        } else if (state.view === "duplicates" && state.dup.loadedOnce) {
          await loadDuplicates(true);
        }
        showToast("已刷新数据");
      } catch (err) {
        showToast(err.message, true);
      }
    });

    // Overview delegation
    document.getElementById("overviewRoot").addEventListener("click", function (ev) {
      const btn = ev.target.closest("[data-action]");
      if (!btn) return;
      const action = btn.dataset.action;
      const account = btn.dataset.account;
      const path = btn.dataset.path;
      if (action === "open-browse") {
        switchView("browse", true);
        openBrowse(account, path, false);
      } else if (action === "rescan") {
        triggerRescan(account, "");
      } else if (action === "cancel-scan") {
        triggerCancel(account);
      } else if (action === "toggle-snapshot") {
        toggleAccountSnapshot(account, path);
      }
    });

    // Browse sidebar & breadcrumbs & rows delegation
    document.getElementById("browseAccountList").addEventListener("click", function (ev) {
      const btn = ev.target.closest(".account-item-btn");
      if (!btn) return;
      const tag = btn.dataset.account;
      const acc = state.accountsByTag[tag];
      openBrowse(tag, acc ? acc.root_path : "/" + tag, false);
    });

    document.getElementById("browseBreadcrumbs").addEventListener("click", function (ev) {
      const btn = ev.target.closest(".crumb-btn");
      if (!btn) return;
      openBrowse(state.browse.accountTag, btn.dataset.path, false);
    });

    document.getElementById("btnRescanCurrentDir").addEventListener("click", function () {
      if (!state.browse.accountTag) return;
      triggerRescan(state.browse.accountTag, state.browse.path);
    });

    document.getElementById("browseSearchForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      loadBrowseSearch(true).catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("btnBrowseClearSearch").addEventListener("click", function () {
      document.getElementById("browseSearchInput").value = "";
      state.browse.searchQuery = "";
      loadBrowseTree(true).catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("btnBrowseLoadMore").addEventListener("click", function () {
      const loader = state.browse.searchMode ? loadBrowseSearch(false) : loadBrowseTree(false);
      loader.catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("browseRows").addEventListener("click", function (ev) {
      const dirBtn = ev.target.closest(".js-open-dir");
      if (dirBtn) {
        openBrowse(state.browse.accountTag, dirBtn.dataset.path, false);
        return;
      }
      const locateBtn = ev.target.closest(".js-locate-dir");
      if (locateBtn) {
        document.getElementById("browseSearchInput").value = "";
        state.browse.searchQuery = "";
        openBrowse(locateBtn.dataset.account, locateBtn.dataset.path, false);
        return;
      }
      const copyBtn = ev.target.closest(".js-copy-path");
      if (copyBtn) {
        copyToClipboard(copyBtn.dataset.path, "已复制路径");
        return;
      }
      const urlBtn = ev.target.closest(".js-copy-url");
      if (urlBtn) {
        copyToClipboard(urlBtn.dataset.url, "已复制 AList 链接");
      }
    });

    // Global Search delegation
    document.getElementById("globalSearchForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      loadGlobalSearch(true).catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("btnSearchLoadMore").addEventListener("click", function () {
      loadGlobalSearch(false).catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("searchRows").addEventListener("click", function (ev) {
      const locateBtn = ev.target.closest(".js-locate-dir");
      if (locateBtn) {
        switchView("browse", true);
        openBrowse(locateBtn.dataset.account, locateBtn.dataset.path, false);
        return;
      }
      const copyBtn = ev.target.closest(".js-copy-path");
      if (copyBtn) {
        copyToClipboard(copyBtn.dataset.path, "已复制路径");
        return;
      }
      const urlBtn = ev.target.closest(".js-copy-url");
      if (urlBtn) {
        copyToClipboard(urlBtn.dataset.url, "已复制 AList 链接");
      }
    });

    // Analytics view delegation
    document.getElementById("analyticsFilterForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      syncUrlHash(true);
      loadAnalytics();
    });

    document.getElementById("categoryChartBox").addEventListener("click", function (ev) {
      const catBtn = ev.target.closest(".js-analytics-cat");
      if (!catBtn) return;
      const cat = catBtn.dataset.category;
      const sel = document.getElementById("analyticsCategorySelect");
      sel.value = sel.value === cat ? "" : cat;
      syncUrlHash(true);
      loadAnalytics();
    });

    document.getElementById("analyticsLargeRows").addEventListener("click", function (ev) {
      const locateBtn = ev.target.closest(".js-locate-dir");
      if (locateBtn) {
        switchView("browse", true);
        openBrowse(locateBtn.dataset.account, locateBtn.dataset.path, false);
        return;
      }
      const copyBtn = ev.target.closest(".js-copy-path");
      if (copyBtn) {
        copyToClipboard(copyBtn.dataset.path, "已复制路径");
        return;
      }
      const urlBtn = ev.target.closest(".js-copy-url");
      if (urlBtn) {
        copyToClipboard(urlBtn.dataset.url, "已复制 AList 链接");
      }
    });

    // Duplicates delegation
    document.getElementById("dupFilterForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      loadDuplicates(true).catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("chkDupOlderOnly").addEventListener("change", function (ev) {
      state.dup.olderOnly = ev.target.checked;
      renderDuplicates();
    });

    document.getElementById("btnDupCollapseAll").addEventListener("click", function () {
      state.dup.expandedKeys.clear();
      renderDuplicates();
    });

    document.getElementById("btnDupExportClientCsv").addEventListener("click", exportClientDuplicatesCsv);

    document.getElementById("btnDupLoadMore").addEventListener("click", function () {
      loadDuplicates(false).catch(function (err) {
        showToast(err.message, true);
      });
    });

    document.getElementById("dupList").addEventListener("click", function (ev) {
      const toggleBtn = ev.target.closest(".js-dup-toggle");
      if (toggleBtn) {
        const key = toggleBtn.dataset.groupKey;
        if (state.dup.expandedKeys.has(key)) {
          state.dup.expandedKeys.delete(key);
        } else {
          state.dup.expandedKeys.add(key);
        }
        renderDuplicates();
        return;
      }
      const locateBtn = ev.target.closest(".js-locate-dir");
      if (locateBtn) {
        switchView("browse", true);
        openBrowse(locateBtn.dataset.account, locateBtn.dataset.path, false);
        return;
      }
      const copyBtn = ev.target.closest(".js-copy-path");
      if (copyBtn) {
        copyToClipboard(copyBtn.dataset.path, "已复制路径");
        return;
      }
      const urlBtn = ev.target.closest(".js-copy-url");
      if (urlBtn) {
        copyToClipboard(urlBtn.dataset.url, "已复制 AList 链接");
      }
    });

    // Overview shortcut to settings & one-click add drive wizard
    const openWizOverview = document.getElementById("btnOpenAddDriveWizard");
    if (openWizOverview) {
      openWizOverview.addEventListener("click", openAddDriveModal);
    }
    const openWizSettings = document.getElementById("btnSettingsOpenWizard");
    if (openWizSettings) {
      openWizSettings.addEventListener("click", openAddDriveModal);
    }
    const goSettingsBtn = document.getElementById("btnOverviewGoSettings");
    if (goSettingsBtn) {
      goSettingsBtn.addEventListener("click", function () {
        switchView("settings", false);
      });
    }

    // Add Cloud Drive Wizard modal events
    document.getElementById("btnCloseAddDriveModal").addEventListener("click", closeAddDriveModal);
    document.getElementById("addDriveModal").addEventListener("click", function (ev) {
      if (ev.target.id === "addDriveModal") closeAddDriveModal();
    });
    document.getElementById("wizardPlatformGrid").addEventListener("click", function (ev) {
      const btn = ev.target.closest(".platform-choice");
      if (!btn) return;
      state.wizard.platform = btn.dataset.platform;
      document.querySelectorAll(".platform-choice").forEach(function (el) {
        el.classList.toggle("active", el.dataset.platform === state.wizard.platform);
      });
    });
    document.getElementById("btnWizardStartAuto").addEventListener("click", startWizardAutoAuth);
    document.getElementById("btnWizardCancelAuth").addEventListener("click", async function () {
      if (!state.wizard.sessionId) return;
      const sid = state.wizard.sessionId;
      state.wizard.sessionId = "";
      stopWizardPolling();
      try {
        await apiFetch("/api/wizard/cancel/" + encodeURIComponent(sid), { method: "POST" });
      } catch (_e) {}
      document.getElementById("btnWizardStartAuto").disabled = false;
      document.getElementById("btnWizardCancelAuth").classList.add("hidden");
      setWizardStatus("已取消本次授权等待", "info");
    });
    document.getElementById("wizardManualForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      submitWizardManualMount();
    });

    // Desktop close confirmation modal bridge (invoked by desktop_app.py on 'X' click)
    const closeModal = document.getElementById("closeConfirmModal");
    function hideCloseModal() {
      if (closeModal) closeModal.classList.add("hidden");
    }
    window.__hubShowClosePrompt = function () {
      if (closeModal) {
        closeModal.classList.remove("hidden");
        return true;
      }
      return false;
    };
    const btnCloseDismiss = document.getElementById("btnCloseConfirmDismiss");
    const btnCloseCancel = document.getElementById("btnCloseCancel");
    const btnCloseMin = document.getElementById("btnCloseMinimizeTray");
    const btnCloseQuit = document.getElementById("btnCloseDirectQuit");
    if (btnCloseDismiss) btnCloseDismiss.addEventListener("click", hideCloseModal);
    if (btnCloseCancel) btnCloseCancel.addEventListener("click", hideCloseModal);
    if (closeModal) {
      closeModal.addEventListener("click", function (ev) {
        if (ev.target.id === "closeConfirmModal") hideCloseModal();
      });
    }
    if (btnCloseMin) {
      btnCloseMin.addEventListener("click", function () {
        hideCloseModal();
        if (window.pywebview && window.pywebview.api && window.pywebview.api.minimize_to_tray) {
          window.pywebview.api.minimize_to_tray();
        }
      });
    }
    if (btnCloseQuit) {
      btnCloseQuit.addEventListener("click", function () {
        hideCloseModal();
        if (window.pywebview && window.pywebview.api && window.pywebview.api.quit_app) {
          window.pywebview.api.quit_app();
        }
      });
    }

    // Settings view events
    document.getElementById("gatewaySettingsForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      saveGatewaySettings();
    });
    document.getElementById("btnTestGateway").addEventListener("click", testGatewayConnection);
    document.getElementById("btnDiscoverMounts").addEventListener("click", discoverAlistMounts);
    document.getElementById("btnImportSelectedMounts").addEventListener("click", importSelectedMounts);
    document.getElementById("btnNewAccount").addEventListener("click", function () {
      openAccountForm(null);
    });
    document.getElementById("btnCancelAccountForm").addEventListener("click", closeAccountForm);
    document.getElementById("accountEditForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      saveAccountForm();
    });

    document.getElementById("settingsAccountsRows").addEventListener("click", function (ev) {
      const editBtn = ev.target.closest(".js-edit-account");
      if (editBtn) {
        const tag = editBtn.dataset.tag;
        const found = state.settings.configuredAccounts.find(function (a) {
          return a.tag === tag;
        });
        if (found) openAccountForm(found);
        return;
      }
      const scanBtn = ev.target.closest(".js-scan-account");
      if (scanBtn) {
        triggerRescan(scanBtn.dataset.tag, "");
        return;
      }
      const delBtn = ev.target.closest(".js-delete-account");
      if (delBtn) {
        deleteConfiguredAccount(delBtn.dataset.tag);
      }
    });

    document.getElementById("schType").addEventListener("change", syncSchedulerFieldVisibility);
    document.getElementById("schedulerSettingsForm").addEventListener("submit", function (ev) {
      ev.preventDefault();
      saveSchedulerSettings();
    });
    document.getElementById("btnRunSchedulerNow").addEventListener("click", triggerSchedulerRunNow);

    // Updater UI events
    const btnTopUpd = document.getElementById("btnTopUpdateBadge");
    if (btnTopUpd) btnTopUpd.addEventListener("click", openUpdateModal);
    const btnCheckUpd = document.getElementById("btnCheckUpdate");
    if (btnCheckUpd) {
      btnCheckUpd.addEventListener("click", function () {
        checkForUpdate(false);
      });
    }
    const btnOpenUpd = document.getElementById("btnOpenUpdateModal");
    if (btnOpenUpd) btnOpenUpd.addEventListener("click", openUpdateModal);
    const updForm = document.getElementById("updaterSettingsForm");
    if (updForm) {
      updForm.addEventListener("submit", function (ev) {
        ev.preventDefault();
        saveUpdaterConfig();
      });
    }
    const btnCloseUpd = document.getElementById("btnCloseUpdateModal");
    if (btnCloseUpd) btnCloseUpd.addEventListener("click", closeUpdateModal);
    const btnLaterUpd = document.getElementById("btnUpdateLater");
    if (btnLaterUpd) btnLaterUpd.addEventListener("click", closeUpdateModal);
    const updModal = document.getElementById("updateModal");
    if (updModal) {
      updModal.addEventListener("click", function (ev) {
        if (ev.target.id === "updateModal") closeUpdateModal();
      });
    }
    const btnStartDl = document.getElementById("btnUpdateStartDownload");
    if (btnStartDl) btnStartDl.addEventListener("click", startUpdateDownload);
    const btnCancelDl = document.getElementById("btnUpdateCancelDownload");
    if (btnCancelDl) btnCancelDl.addEventListener("click", cancelUpdateDownload);
    const btnApplyUpd = document.getElementById("btnUpdateApplyNow");
    if (btnApplyUpd) btnApplyUpd.addEventListener("click", applyDownloadedUpdate);

    // Visibility-aware smart polling
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "hidden") {
        stopPolling();
      } else if (state.scanStatus.has_active_jobs) {
        pollScanStatus();
      }
    });

    window.addEventListener("hashchange", function () {
      applyHashState();
    });
  }

  async function applyHashState() {
    const parsed = U.parseHashState(window.location.hash);
    switchView(parsed.view, true);

    if (parsed.view === "browse") {
      const tag = parsed.params.account || (state.accounts[0] && state.accounts[0].tag) || "";
      if (tag) {
        const acc = state.accountsByTag[tag];
        const path = parsed.params.path || (acc ? acc.root_path : "/" + tag);
        if (parsed.params.q) {
          document.getElementById("browseSearchInput").value = parsed.params.q;
          state.browse.searchQuery = parsed.params.q;
          state.browse.searchMode = true;
        }
        await openBrowse(tag, path, true);
      }
    } else if (parsed.view === "search") {
      if (parsed.params.q !== undefined) document.getElementById("searchQueryInput").value = parsed.params.q;
      if (parsed.params.platform !== undefined) document.getElementById("searchPlatformSelect").value = parsed.params.platform;
      if (parsed.params.account !== undefined) document.getElementById("searchAccountSelect").value = parsed.params.account;
      if (parsed.params.type !== undefined) document.getElementById("searchTypeSelect").value = parsed.params.type;
      if (parsed.params.category !== undefined) document.getElementById("searchCategorySelect").value = parsed.params.category;
      if (parsed.params.prefix !== undefined) document.getElementById("searchPrefixInput").value = parsed.params.prefix;
      if (parsed.params.q || parsed.params.platform || parsed.params.account || parsed.params.category || parsed.params.prefix) {
        await loadGlobalSearch(true);
      }
    } else if (parsed.view === "analytics") {
      if (parsed.params.platform !== undefined) document.getElementById("analyticsPlatformSelect").value = parsed.params.platform;
      if (parsed.params.account !== undefined) document.getElementById("analyticsAccountSelect").value = parsed.params.account;
      if (parsed.params.category !== undefined) document.getElementById("analyticsCategorySelect").value = parsed.params.category;
      if (parsed.params.top !== undefined) document.getElementById("analyticsTopLimitSelect").value = parsed.params.top;
      await loadAnalytics();
    } else if (parsed.view === "duplicates") {
      if (parsed.params.min_size !== undefined) document.getElementById("dupMinSizeSelect").value = parsed.params.min_size;
      if (parsed.params.platform !== undefined) document.getElementById("dupPlatformSelect").value = parsed.params.platform;
      if (parsed.params.scope !== undefined) document.getElementById("dupScopeSelect").value = parsed.params.scope;
      if (parsed.params.q !== undefined) document.getElementById("dupQueryInput").value = parsed.params.q;
      await loadDuplicates(true);
    }
  }

  async function init() {
    syncThemeButton();
    bindEvents();
    try {
      await loadAccounts();
      await pollScanStatus();
      await applyHashState();
    } catch (err) {
      showToast("初始化加载失败：" + err.message, true);
    }

    // Silent background update check 3s after launch (never blocks startup)
    setTimeout(async function () {
      try {
        const st = await apiFetch("/api/updater/status");
        renderUpdaterUI(st, false);
        if (st.auto_check) {
          await checkForUpdate(true);
        }
      } catch (_err) {
        // ignore silent startup update errors
      }
    }, 3000);
  }

  init();
})();
