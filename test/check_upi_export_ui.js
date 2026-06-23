"use strict";

// Structural check cho UPI export Plus/Free UI (Phase 3).
// Pattern theo check_telegram_upi_ui.js — không chạy DOM thật, chỉ assert
// markup + wiring tồn tại trong source.

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const upiSource = fs.readFileSync(path.join(root, "web/static/upi.js"), "utf8");
const htmlSource = fs.readFileSync(path.join(root, "web/static/index.html"), "utf8");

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

check("upi.js syntax", () => new vm.Script(upiSource));

check("HTML: export button + panel ids", () => {
  const ids = [
    'id="upi-btn-export"',
    'id="upi-export-panel"',
    'id="upi-export-plus"',
    'id="upi-export-free"',
    'id="upi-btn-copy-plus"',
    'id="upi-btn-copy-free"',
    'id="upi-export-warn"',
    'id="upi-export-plus-count"',
    'id="upi-export-free-count"',
  ];
  for (const id of ids) {
    if (!htmlSource.includes(id)) throw new Error(`missing ${id}`);
  }
});

check("upi.js: fetch /api/upi/export", () => {
  if (!upiSource.includes("/api/upi/export")) throw new Error("missing endpoint call");
});

check("upi.js: copy qua GptUi.copyText (không raw clipboard)", () => {
  if (!upiSource.includes("window.GptUi.copyText")) {
    throw new Error("missing GptUi.copyText");
  }
});

check("upi.js: dùng unchecked_count cho warning", () => {
  if (!upiSource.includes("unchecked_count")) throw new Error("missing unchecked_count usage");
});

console.log(`\n=== RESULT: ${passed} passed, ${failed} failed ===`);
process.exitCode = failed ? 1 : 0;
