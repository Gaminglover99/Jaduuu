"use strict";

// Discovery UI — nút "Quét nhóm" → checklist → fill worker_chat_ids.
// Harness = vm.Script syntax + source.includes() (KHÔNG jsdom). String-match
// không chứng minh render → verify thủ công web UI bắt buộc.

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const settingsSource = fs.readFileSync(
  path.join(root, "web/static/settings_panel.js"),
  "utf8",
);
const htmlSource = fs.readFileSync(path.join(root, "web/static/index.html"), "utf8");
const serverSource = fs.readFileSync(path.join(root, "web/server.py"), "utf8");

let passed = 0;
let failed = 0;

function check(label, fn) {
  try {
    fn();
    console.log(`[PASS] ${label}`);
    passed += 1;
  } catch (error) {
    console.log(`[FAIL] ${label} :: ${error.message}`);
    failed += 1;
  }
}

check("settings_panel.js syntax", () => new vm.Script(settingsSource));

check("has discoverGroups/renderDiscoverList/applyDiscoverSelection", () => {
  ["discoverGroups", "renderDiscoverList", "applyDiscoverSelection"].forEach((fn) => {
    if (!settingsSource.includes(fn)) throw new Error("missing " + fn);
  });
});

check("title rendered via textContent, NOT innerHTML (C7 XSS)", () => {
  const block = settingsSource.slice(
    settingsSource.indexOf("function renderDiscoverList"),
    settingsSource.indexOf("function renderDiscoverList") + 1400,
  );
  if (!/\.textContent\s*=/.test(block)) throw new Error("không dùng textContent");
  if (/\.innerHTML\s*=/.test(block)) throw new Error("dùng innerHTML cho discover list (XSS)");
});

check("applyDiscoverSelection dedup (Set) + cap 20 + loại admin (C8)", () => {
  const block = settingsSource.slice(
    settingsSource.indexOf("function applyDiscoverSelection"),
    settingsSource.indexOf("function applyDiscoverSelection") + 800,
  );
  if (!/new Set\(/.test(block)) throw new Error("thiếu Set dedup");
  if (!/\.slice\(0,\s*20\)/.test(block)) throw new Error("thiếu cap 20");
  if (!/admin/i.test(block)) throw new Error("không loại admin");
});

check("discoverGroups guards formDirty (C10) + disables button (C13)", () => {
  const block = settingsSource.slice(
    settingsSource.indexOf("function discoverGroups"),
    settingsSource.indexOf("function discoverGroups") + 600,
  );
  if (!/formDirty/.test(block)) throw new Error("thiếu guard formDirty (Save-first)");
  if (!/disabled\s*=\s*true/.test(block)) throw new Error("thiếu disable button");
});

check("formDirty defined", () => {
  if (!settingsSource.includes("function formDirty")) throw new Error("missing formDirty");
});

check("index.html has discover button + list + caption", () => {
  if (!htmlSource.includes('id="telegram-discover"')) throw new Error("missing button");
  if (!htmlSource.includes('id="telegram-discover-list"')) throw new Error("missing list container");
  if (!/\/start/.test(htmlSource)) throw new Error("missing /start caption (C14)");
});

check("server.py dedup worker_chat_ids (C8)", () => {
  if (!/dict\.fromkeys\(worker_chat_ids\)/.test(serverSource)) {
    throw new Error("missing server-side dedup");
  }
});

console.log(`\n=== RESULT: ${passed} passed, ${failed} failed ===`);
process.exitCode = failed ? 1 : 0;
