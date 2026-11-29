// Usage: node scripts/dashboard-screenshots.mjs <new output dir> <temporary chrome profile dir>
// Needs the dev stack (web :3000, api :8000) and Google Chrome. Uses the public local demo key.
// Minimal CDP driver: set the local demo project key, click each dashboard tab, screenshot.
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, existsSync } from "node:fs";
const [outDir, chromeProfile] = process.argv.slice(2);
// Optional overrides for a tunnelled staging stack; the key is read from a file and never printed.
const dashboardUrl = process.env.ARGUS_DASHBOARD_URL ?? "http://localhost:3000";
const projectKey = process.env.ARGUS_DASHBOARD_KEY_FILE
  ? (await import("node:fs")).readFileSync(process.env.ARGUS_DASHBOARD_KEY_FILE, "utf8").trim()
  : "argus_local_development_key_change_me";
if (existsSync(outDir)) { console.error("output exists"); process.exit(1); }
mkdirSync(outDir, { recursive: true });
const chrome = spawn("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  ["--headless=new", "--remote-debugging-port=9333", `--user-data-dir=${chromeProfile}`, "--window-size=1600,1100", "--hide-scrollbars", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let targets;
for (let i = 0; i < 50; i++) { try { targets = await (await fetch("http://127.0.0.1:9333/json")).json(); break; } catch { await sleep(200); } }
const page = targets.find((t) => t.type === "page");
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r) => ws.addEventListener("open", r));
let id = 0; const pending = new Map(); const errors = [];
ws.addEventListener("message", (e) => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } if (m.method === "Runtime.exceptionThrown") errors.push((m.params.exceptionDetails.exception?.description ?? m.params.exceptionDetails.text).slice(0, 600)); if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") errors.push(m.params.args.map((a) => a.value ?? a.description).join(" ")); });
const send = (method, params = {}) => new Promise((r) => { const n = ++id; pending.set(n, r); ws.send(JSON.stringify({ id: n, method, params })); });
const evaluate = async (expression) => (await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true })).result?.result?.value;
await send("Runtime.enable"); await send("Page.enable");
await send("Emulation.setDeviceMetricsOverride", { width: 1600, height: 1100, deviceScaleFactor: 1, mobile: false });
await send("Page.navigate", { url: dashboardUrl }); await sleep(2500);
await evaluate(`localStorage.setItem("argus_api_key", ${JSON.stringify(projectKey)})`);
await send("Page.reload"); await sleep(3000);
const tabs = ["Overview", "Agents", "Trace Explorer", "Guardrails", "Evaluation Lab", "Improvement Studio", "Live Demo"];
const report = {};
for (const [i, tab] of tabs.entries()) {
  await evaluate(`[...document.querySelectorAll("nav button")].find(b => b.textContent.trim() === ${JSON.stringify(tab)})?.click()`);
  await sleep(2500);
  const height = await evaluate(`Math.min(document.documentElement.scrollHeight, 4000)`);
  await send("Emulation.setDeviceMetricsOverride", { width: 1600, height, deviceScaleFactor: 1, mobile: false });
  await sleep(400);
  const shot = await send("Page.captureScreenshot", { format: "png" });
  const file = `${outDir}/${String(i + 1).padStart(2, "0")}-${tab.toLowerCase().replace(/ /g, "-")}.png`;
  writeFileSync(file, Buffer.from(shot.result.data, "base64"));
  report[tab] = { file, alerts: await evaluate(`[...document.querySelectorAll('[role=alert]')].map(e => e.textContent)`), loading: await evaluate(`document.body.innerText.includes("Loading…")`) };
  await send("Emulation.setDeviceMetricsOverride", { width: 1600, height: 1100, deviceScaleFactor: 1, mobile: false });
}
report.console_errors = errors;
writeFileSync(`${outDir}/capture-report.json`, JSON.stringify(report, null, 2));
console.log(JSON.stringify(report, null, 2));
ws.close(); chrome.kill();
