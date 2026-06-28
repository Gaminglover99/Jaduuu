"use strict";

// Batch stats UI — applyGateMetrics render breakdown ✅Plus ⌛Expired ❌Error
// per group + tổng Plus, và VẪN hiện khi gate tắt (max_live_qr=0) nếu có stats.
//
// Harness = vm.Script syntax-check + source.includes() (KHÔNG jsdom/DOM).
// String-match không chứng minh render → verify thủ công web UI bắt buộc.

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const upiSource = fs.readFileSync(path.join(root, "web/static/upi.js"), "utf8");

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

check("applyGateMetrics renders plus/expired/error per group", () => {
  if (!/g\.plus/.test(upiSource) || !/g\.expired/.test(upiSource) || !/g\.error/.test(upiSource)) {
    throw new Error("missing per-group plus/expired/error render");
  }
});

check("applyGateMetrics uses plus_total", () => {
  if (!upiSource.includes("plus_total")) {
    throw new Error("missing plus_total");
  }
});

check("guard does not hide panel when gate off but stats present", () => {
  // Guard mới: chỉ ẩn khi groups rỗng VÀ live_total==0 VÀ plus_total==0.
  // Không còn early-return chỉ vì !data.max_live_qr.
  const block = upiSource.slice(
    upiSource.indexOf("function applyGateMetrics"),
    upiSource.indexOf("function applyGateMetrics") + 1200,
  );
  if (/!\s*data\.max_live_qr\b[^]*?\|\|[^]*?length === 0\)\s*\{[^]*?display = 'none'/.test(block)) {
    throw new Error("vẫn ẩn panel khi gate tắt (guard cũ)");
  }
  if (!/plus_total/.test(block)) {
    throw new Error("guard không tham chiếu plus_total → không xét stats");
  }
});

console.log(`\n=== RESULT: ${passed} passed, ${failed} failed ===`);
process.exitCode = failed ? 1 : 0;
