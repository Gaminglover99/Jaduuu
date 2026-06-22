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
check("Telegram admin input exists", () => {
  if (!htmlSource.includes('id="tg-admin-chat-id"')) throw new Error("missing input");
});
check("Telegram load/save/test admin_chat_id", () => {
  if (!settingsSource.includes("data.admin_chat_id")) throw new Error("missing load");
  if (!settingsSource.includes("admin_chat_id: dom.tgAdminChatId.value.trim()")) {
    throw new Error("missing payload");
  }
});
check("UPI Plus-check delay input bounds", () => {
  const pattern = /id="upi-plus-check-delay"[^>]*min="0"[^>]*max="3600"/;
  if (!pattern.test(htmlSource)) throw new Error("missing bounds");
});
check("UPI delay save + hydrate", () => {
  if (!upiSource.includes("plus_check_delay: plusCheckDelay")) {
    throw new Error("missing run payload");
  }
  if (!upiSource.includes("plus_check_delay: val")) {
    throw new Error("missing change payload");
  }
  if (!upiSource.includes("hydratePlusCheckDelay(cfg.plus_check_delay)")) {
    throw new Error("missing config hydrate");
  }
  if (!upiSource.includes("hydratePlusCheckDelay(snap.plus_check_delay)")) {
    throw new Error("missing snapshot hydrate");
  }
});

console.log(`\n=== RESULT: ${passed} passed, ${failed} failed ===`);
process.exitCode = failed ? 1 : 0;
