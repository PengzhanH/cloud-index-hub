/* Pure utility functions for Cloud Index Hub (browser + optional Node testability). */
(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.HubUtils = factory();
  }
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatBytes(bytes) {
    const num = Number(bytes || 0);
    if (!Number.isFinite(num) || num <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let idx = 0;
    let val = num;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return (idx === 0 ? val.toFixed(0) : val.toFixed(val >= 100 ? 1 : 2)) + " " + units[idx];
  }

  function formatDateTime(iso) {
    if (!iso) return "-";
    return String(iso).replace("T", " ").replace("Z", "");
  }

  function normalizePath(path) {
    if (!path) return "/";
    let cleaned = String(path).trim().replace(/\\/g, "/").replace(/\/+/g, "/");
    if (!cleaned) return "/";
    if (!cleaned.startsWith("/")) cleaned = "/" + cleaned;
    if (cleaned.length > 1 && cleaned.endsWith("/")) {
      cleaned = cleaned.replace(/\/+$/, "");
    }
    return cleaned || "/";
  }

  function getParentPath(fullPath) {
    const norm = normalizePath(fullPath);
    if (norm === "/") return "/";
    const idx = norm.lastIndexOf("/");
    return idx <= 0 ? "/" : norm.slice(0, idx);
  }

  function splitBreadcrumbs(currentPath, rootPath) {
    const normCurrent = normalizePath(currentPath);
    const normRoot = normalizePath(rootPath || "/");
    const crumbs = [];

    if (normRoot !== "/" && (normCurrent === normRoot || normCurrent.startsWith(normRoot + "/"))) {
      crumbs.push({ label: normRoot, path: normRoot });
      const rel = normCurrent.slice(normRoot.length).replace(/^\/+/, "");
      if (rel) {
        let acc = normRoot;
        for (const seg of rel.split("/")) {
          acc = acc + "/" + seg;
          crumbs.push({ label: seg, path: acc });
        }
      }
      return crumbs;
    }

    crumbs.push({ label: "/", path: "/" });
    const parts = normCurrent.replace(/^\/+/, "").split("/").filter(Boolean);
    let acc = "";
    for (const seg of parts) {
      acc += "/" + seg;
      crumbs.push({ label: seg, path: acc });
    }
    return crumbs;
  }

  function parseTimestampMs(raw) {
    if (!raw) return null;
    const text = String(raw).trim();
    if (!text) return null;
    let candidate = text.replace(" ", "T");
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(candidate)) {
      candidate += "Z";
    }
    const ms = Date.parse(candidate);
    return Number.isNaN(ms) ? null : ms;
  }

  /**
   * Annotate duplicate copies with advisory retention_hint and age_rank.
   * Ties at latest modified_at are all marked 'keep_latest'.
   */
  function annotateCopiesWithRetention(copies) {
    const parsed = (copies || []).map(function (c) {
      return { copy: c, ts: parseTimestampMs(c.modified_at) };
    });

    const uniqueTs = Array.from(
      new Set(
        parsed
          .filter(function (p) {
            return p.ts !== null;
          })
          .map(function (p) {
            return p.ts;
          })
      )
    ).sort(function (a, b) {
      return b - a;
    });

    if (uniqueTs.length === 0) {
      return parsed.map(function (p) {
        return Object.assign({}, p.copy, {
          age_rank: null,
          retention_hint: "unknown",
        });
      });
    }

    const latestTs = uniqueTs[0];
    const rankMap = new Map();
    uniqueTs.forEach(function (ts, idx) {
      rankMap.set(ts, idx + 1);
    });

    return parsed.map(function (p) {
      if (p.ts === null) {
        return Object.assign({}, p.copy, {
          age_rank: null,
          retention_hint: "unknown",
        });
      }
      if (p.ts === latestTs) {
        return Object.assign({}, p.copy, {
          age_rank: 1,
          retention_hint: "keep_latest",
        });
      }
      return Object.assign({}, p.copy, {
        age_rank: rankMap.get(p.ts),
        retention_hint: "review_candidate",
      });
    });
  }

  function sanitizeCsvCell(value) {
    if (value === null || value === undefined) return "";
    const text = String(value);
    if (!text) return "";
    const stripped = text.replace(/^ +/, "");
    if (
      text[0] === "\t" ||
      text[0] === "\r" ||
      (stripped && ["=", "+", "-", "@"].indexOf(stripped[0]) !== -1)
    ) {
      return "'" + text;
    }
    return text;
  }

  function escapeCsvField(value) {
    const safe = sanitizeCsvCell(value);
    if (/[",\r\n]/.test(safe)) {
      return '"' + safe.replace(/"/g, '""') + '"';
    }
    return safe;
  }

  function buildDuplicatesCsv(groups) {
    const header = [
      "file_name",
      "size_bytes",
      "copy_count",
      "account_count",
      "redundant_bytes",
      "platform",
      "account_tag",
      "full_path",
      "modified_at",
      "age_rank",
      "retention_hint",
      "alist_url",
    ];
    const lines = [header.join(",")];

    (groups || []).forEach(function (g) {
      const annotated = annotateCopiesWithRetention(g.copies || []);
      annotated.forEach(function (c) {
        const row = [
          escapeCsvField(g.file_name),
          String(g.size || 0),
          String(g.copy_count || annotated.length),
          String(g.account_count || 0),
          String(g.redundant_bytes || 0),
          escapeCsvField(c.platform),
          escapeCsvField(c.account_tag),
          escapeCsvField(c.full_path),
          escapeCsvField(c.modified_at || ""),
          c.age_rank === null || c.age_rank === undefined ? "" : String(c.age_rank),
          escapeCsvField(c.retention_hint),
          escapeCsvField(c.alist_url || ""),
        ];
        lines.push(row.join(","));
      });
    });

    return "\uFEFF" + lines.join("\r\n") + "\r\n";
  }

  const CATEGORY_COLORS = {
    video: "#8b5cf6",
    image: "#10b981",
    audio: "#06b6d4",
    document: "#3b82f6",
    archive: "#f97316",
    code_app: "#f43f5e",
    other: "#64748b",
    dir: "#d97706",
  };

  const CATEGORY_LABELS = {
    video: "视频",
    image: "图片",
    audio: "音频",
    document: "文档",
    archive: "压缩包与镜像",
    code_app: "程序与代码",
    other: "其他",
    dir: "文件夹",
  };

  const EXT_MAP = {
    mp4: "video", mkv: "video", avi: "video", mov: "video", wmv: "video",
    flv: "video", webm: "video", m4v: "video", ts: "video", rmvb: "video",
    mpeg: "video", mpg: "video",
    jpg: "image", jpeg: "image", png: "image", gif: "image", webp: "image",
    bmp: "image", svg: "image", heic: "image", raw: "image", tiff: "image",
    ico: "image", psd: "image",
    mp3: "audio", flac: "audio", wav: "audio", aac: "audio", ogg: "audio",
    m4a: "audio", wma: "audio", ape: "audio", opus: "audio",
    pdf: "document", doc: "document", docx: "document", xls: "document",
    xlsx: "document", ppt: "document", pptx: "document", txt: "document",
    md: "document", csv: "document", epub: "document", mobi: "document",
    azw3: "document", rtf: "document", pages: "document", numbers: "document",
    key: "document",
    zip: "archive", rar: "archive", "7z": "archive", tar: "archive",
    gz: "archive", tgz: "archive", bz2: "archive", xz: "archive",
    iso: "archive", dmg: "archive",
    exe: "code_app", msi: "code_app", apk: "code_app", deb: "code_app",
    rpm: "code_app", appimage: "code_app", py: "code_app", js: "code_app",
    ts: "code_app", jsx: "code_app", tsx: "code_app", html: "code_app",
    css: "code_app", json: "code_app", yaml: "code_app", yml: "code_app",
    sql: "code_app", sh: "code_app", ps1: "code_app", go: "code_app",
    rs: "code_app", java: "code_app", c: "code_app", cpp: "code_app",
    h: "code_app",
  };

  function getFileTypeInfo(fileName, isDir) {
    if (isDir) {
      return {
        category: "dir",
        label: CATEGORY_LABELS.dir,
        shortBadge: "DIR",
        color: CATEGORY_COLORS.dir,
      };
    }
    const raw = String(fileName || "").trim();
    const dotIdx = raw.lastIndexOf(".");
    const ext =
      dotIdx > 0 && dotIdx < raw.length - 1
        ? raw.slice(dotIdx + 1).toLowerCase()
        : "";
    const category = (ext && EXT_MAP[ext]) || "other";
    const shortBadge = ext ? ext.slice(0, 4).toUpperCase() : "FILE";
    return {
      category: category,
      label: CATEGORY_LABELS[category] || "其他",
      shortBadge: shortBadge,
      color: CATEGORY_COLORS[category] || CATEGORY_COLORS.other,
    };
  }

  function renderTypeBadge(fileName, isDir) {
    const info = getFileTypeInfo(fileName, isDir);
    return (
      '<span class="type-badge type-' +
      escapeHtml(info.category) +
      '" title="' +
      escapeHtml(info.label) +
      '">' +
      escapeHtml(info.shortBadge) +
      "</span>"
    );
  }

  function parseHashState(hashStr) {
    const raw = (hashStr || "").replace(/^#/, "");
    if (!raw) return { view: "overview", params: {} };
    const qIdx = raw.indexOf("?");
    const view = (qIdx === -1 ? raw : raw.slice(0, qIdx)) || "overview";
    const params = {};
    if (qIdx !== -1) {
      const sp = new URLSearchParams(raw.slice(qIdx + 1));
      sp.forEach(function (v, k) {
        params[k] = v;
      });
    }
    return { view: view, params: params };
  }

  function serializeHashState(view, params) {
    const sp = new URLSearchParams();
    Object.keys(params || {}).forEach(function (k) {
      const val = params[k];
      if (val !== undefined && val !== null && String(val) !== "") {
        sp.set(k, String(val));
      }
    });
    const qs = sp.toString();
    return "#" + view + (qs ? "?" + qs : "");
  }

  return {
    escapeHtml: escapeHtml,
    formatBytes: formatBytes,
    formatDateTime: formatDateTime,
    normalizePath: normalizePath,
    getParentPath: getParentPath,
    splitBreadcrumbs: splitBreadcrumbs,
    annotateCopiesWithRetention: annotateCopiesWithRetention,
    sanitizeCsvCell: sanitizeCsvCell,
    escapeCsvField: escapeCsvField,
    buildDuplicatesCsv: buildDuplicatesCsv,
    parseHashState: parseHashState,
    serializeHashState: serializeHashState,
    getFileTypeInfo: getFileTypeInfo,
    renderTypeBadge: renderTypeBadge,
    CATEGORY_COLORS: CATEGORY_COLORS,
    CATEGORY_LABELS: CATEGORY_LABELS,
  };
});
