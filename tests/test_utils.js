"use strict";

const assert = require("node:assert/strict");
const u = require("../static/utils.js");

// HTML escaping
assert.equal(u.escapeHtml(`<img src="x" onerror='alert(1)'>`), "&lt;img src=&quot;x&quot; onerror=&#39;alert(1)&#39;&gt;");

// Path & breadcrumb helpers
assert.equal(u.normalizePath("baidu_main/工作/"), "/baidu_main/工作");
assert.equal(u.getParentPath("/baidu_main/工作/周报.pdf"), "/baidu_main/工作");
const crumbs = u.splitBreadcrumbs("/baidu_main/工作/Q4", "/baidu_main");
assert.deepEqual(crumbs, [
  { label: "/baidu_main", path: "/baidu_main" },
  { label: "工作", path: "/baidu_main/工作" },
  { label: "Q4", path: "/baidu_main/工作/Q4" },
]);

// Retention annotation (including tied latest, older, missing)
const annotated = u.annotateCopiesWithRetention([
  { id: 1, modified_at: "2026-11-20T10:00:00Z" },
  { id: 2, modified_at: "2026-11-20 10:00:00" },
  { id: 3, modified_at: "2026-10-01T10:00:00Z" },
  { id: 4, modified_at: "" },
]);
assert.equal(annotated[0].retention_hint, "keep_latest");
assert.equal(annotated[0].age_rank, 1);
assert.equal(annotated[1].retention_hint, "keep_latest");
assert.equal(annotated[1].age_rank, 1);
assert.equal(annotated[2].retention_hint, "review_candidate");
assert.equal(annotated[2].age_rank, 2);
assert.equal(annotated[3].retention_hint, "unknown");
assert.equal(annotated[3].age_rank, null);

// All missing timestamps -> unknown
const allMissing = u.annotateCopiesWithRetention([{ id: 1, modified_at: "" }]);
assert.equal(allMissing[0].retention_hint, "unknown");

// CSV formula neutralization & RFC4180 serialization
assert.equal(u.sanitizeCsvCell("=SUM(1,1)"), "'=SUM(1,1)");
assert.equal(u.sanitizeCsvCell(" @cmd"), "' @cmd");
assert.equal(u.sanitizeCsvCell("+1+1"), "'+1+1");
assert.equal(u.sanitizeCsvCell("\t=1"), "'\t=1");
assert.equal(u.sanitizeCsvCell("normal.pdf"), "normal.pdf");

const csv = u.buildDuplicatesCsv([
  {
    file_name: '=bad,"file".csv',
    size: 1024,
    copy_count: 2,
    account_count: 2,
    redundant_bytes: 1024,
    copies: [
      {
        platform: "baidu",
        account_tag: "baidu_main",
        full_path: '/baidu_main/=bad,"file".csv',
        modified_at: "2026-11-20T10:00:00Z",
        alist_url: "http://127.0.0.1:5244/baidu_main/test",
      },
      {
        platform: "aliyun",
        account_tag: "aliyun_work",
        full_path: '/aliyun_work/=bad,"file".csv',
        modified_at: "2026-10-01T10:00:00Z",
        alist_url: "http://127.0.0.1:5244/aliyun_work/test",
      },
    ],
  },
]);
assert.ok(csv.startsWith("\uFEFF"), "CSV must start with UTF-8 BOM");
assert.ok(csv.includes("\r\n"), "CSV must use CRLF line endings");
assert.ok(csv.includes('"\'=bad,""file"".csv"'), "CSV must neutralize formula and escape quotes");
assert.ok(csv.includes("keep_latest") && csv.includes("review_candidate"));

// Hash state round-trip
const hash = u.serializeHashState("browse", { account: "baidu_main", path: "/baidu_main/工作" });
const parsed = u.parseHashState(hash);
assert.equal(parsed.view, "browse");
assert.equal(parsed.params.account, "baidu_main");
assert.equal(parsed.params.path, "/baidu_main/工作");

// File extension classification & colorful badge rendering
assert.equal(u.getFileTypeInfo("demo.mp4", false).category, "video");
assert.equal(u.getFileTypeInfo("photo.PNG", false).category, "image");
assert.equal(u.getFileTypeInfo("report.pdf", false).category, "document");
assert.equal(u.getFileTypeInfo("archive.tar.gz", false).category, "archive");
assert.equal(u.getFileTypeInfo("app.py", false).category, "code_app");
assert.equal(u.getFileTypeInfo("folder", true).category, "dir");
assert.ok(u.renderTypeBadge("movie.mp4", false).includes("type-video"));
assert.ok(u.renderTypeBadge("<bad>.pdf", false).includes("type-document"));

console.log("ALL_JS_UTILS_TESTS_PASSED");
