"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const settingsSource = fs.readFileSync(
  path.join(root, "web/static/settings_panel.js"),
  "utf8",
);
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

check("settings_panel.js syntax", () => new vm.Script(settingsSource));
check("upi.js syntax", () => new vm.Script(upiSource));

check("index.html worker textarea exists", () => {
  if (!htmlSource.includes('id="telegram-worker-chat-ids"')) {
    throw new Error("missing worker textarea");
  }
});

check("index.html single chat_id input removed", () => {
  if (htmlSource.includes('id="telegram-chat-id"')) {
    throw new Error("legacy single chat_id input still present");
  }
});

check("index.html max_live_qr field", () => {
  const pattern = /id="upi-max-live-qr"[^>]*min="0"[^>]*max="50"/;
  if (!pattern.test(htmlSource)) throw new Error("missing max_live_qr bounds");
});

check("index.html gate metrics container", () => {
  if (!htmlSource.includes('id="upi-gate-metrics"')) {
    throw new Error("missing gate metrics container");
  }
});

check("settings_panel.js worker_chat_ids split logic", () => {
  if (!settingsSource.includes("worker_chat_ids")) {
    throw new Error("missing worker_chat_ids in payload");
  }
  if (!settingsSource.includes("split(")) {
    throw new Error("missing textarea split");
  }
});

check("settings_panel.js no longer refs telegram-chat-id", () => {
  if (settingsSource.includes('"telegram-chat-id"')) {
    throw new Error("still refs telegram-chat-id");
  }
});

check("upi.js gate SSE handler + render", () => {
  if (!upiSource.includes("data.type === 'gate'")) {
    throw new Error("missing gate SSE branch");
  }
  if (!upiSource.includes("applyGateMetrics")) {
    throw new Error("missing applyGateMetrics");
  }
});

check("upi.js max_live_qr hydrate/save", () => {
  if (!upiSource.includes("max_live_qr")) {
    throw new Error("missing max_live_qr wiring");
  }
});

console.log(`\n=== RESULT: ${passed} passed, ${failed} failed ===`);
process.exitCode = failed ? 1 : 0;
