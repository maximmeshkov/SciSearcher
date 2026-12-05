import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const url = new URL(process.argv[2]).href;
const profile = await mkdtemp(join(tmpdir(), "scisearcher-browser-"));
const chrome = spawn(process.env.CHROME_BIN || "google-chrome", [
  "--headless", "--disable-gpu", "--no-first-run", "--disable-extensions",
  "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank",
], { windowsHide: true, stdio: ["ignore", "ignore", "pipe"] });
let spawnError;
let chromeStderr = "";
chrome.on("error", (error) => { spawnError = error; });
chrome.stderr.on("data", (chunk) => { chromeStderr = (chromeStderr + chunk).slice(-3000); });
let conn;
let seq = 0;

async function until(check, label, timeout = 12000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    if (spawnError) throw spawnError;
    if (chrome.exitCode !== null || chrome.signalCode) {
      throw new Error("Chrome exited during " + label + ": " + (chrome.exitCode ?? chrome.signalCode)
        + "\n" + chromeStderr);
    }
    const result = await check();
    if (result) return result;
    await delay(100);
  }
  throw new Error("Timed out: " + label + (chromeStderr ? "\n" + chromeStderr : ""));
}

function cdp(method, params = {}) {
  const id = ++seq;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => done(new Error("CDP timeout: " + method)), 8000);
    function done(error, result) {
      clearTimeout(timer);
      conn.removeEventListener("message", receive);
      if (error) reject(error);
      else resolve(result);
    }
    function receive(event) {
      const data = JSON.parse(event.data);
      if (data.id !== id) return;
      done(data.error && new Error(data.error.message), data.result);
    }
    conn.addEventListener("message", receive);
    conn.send(JSON.stringify({id, method, params}));
  });
}

async function page(fn, ...args) {
  const reply = await cdp("Runtime.evaluate", {
    expression: "(" + fn.toString() + ")(..." + JSON.stringify(args) + ")",
    returnByValue: true, awaitPromise: true,
  });
  if (reply.exceptionDetails) throw new Error(reply.result.description || reply.exceptionDetails.text);
  return reply.result.value;
}

function click(selector) {
  return page((selector) => document.querySelector(selector).click(), selector);
}

try {
  const port = await until(async () => {
    try { return (await readFile(join(profile, "DevToolsActivePort"), "utf8")).split("\n")[0]; }
    catch (error) { if (error.code !== "ENOENT") throw error; }
  }, "Chrome debugger", 35000);
  const tabs = await (await fetch("http://127.0.0.1:" + port + "/json/list")).json();
  conn = new WebSocket(tabs.find((target) => target.type === "page").webSocketDebuggerUrl);
  await until(() => conn.readyState === WebSocket.OPEN, "browser connection");
  await cdp("Page.navigate", {url});
  await until(() => page(() => document.querySelector("#welcome-create")?.getClientRects().length), "library editor entry");
  await until(() => page(() => document.querySelector("#app-version")?.getClientRects().length), "application version");
  assert.equal(await page(async () => {
    const info = await (await fetch("/api/info")).json();
    return document.querySelector("#app-version").textContent === info.version && Boolean(info.version);
  }), true);
  await click("#open-model-settings");
  await until(() => page(() => !document.querySelector("#models-fields").disabled), "saved model profile");
  await click(".discover-models");
  await until(() => page(() => [...document.querySelectorAll(".server-model-select")].every(
    (select) => !select.hidden && select.options.length === 9)), "all visible model selectors with eight models");
  await page(() => {
    for (const [role, picked] of [["embedding", "embed-fixture"], ["chat", "chat-fixture"],
                                  ["mineru", "mineru-fixture"]]) {
      const select = document.querySelector('[data-model-role="' + role + '"]');
      select.value = picked;
      select.dispatchEvent(new Event("change", {bubbles: true}));
    }
    const global = document.querySelector("#embedding-model");
    global.value = "missing-model";
    global.dispatchEvent(new Event("input", {bubbles: true}));
  });
  assert.match(await page(() => document.querySelector("#model-routing-note").innerText), /missing-model.*нет включённого профиля/);
  assert.deepEqual(await page(() => [...document.querySelectorAll(".model-profile input[name$='_model']")]
    .map((input) => input.value)), ["embed-fixture", "chat-fixture", "mineru-fixture"]);
  await page(() => document.querySelector("#models-dialog").close());
  await click("#welcome-create");
  await until(() => page(() => document.querySelector("#library-dialog").open), "library settings");
  assert.equal(await page(() => Boolean(document.querySelector("#editor-auto-sources [value=ieee]"))), true,
    "IEEE must be directly selectable in the library editor");
  assert.equal(await page(() => document.querySelector("#editor-query").open), true, "Search phrases are visible immediately");
  assert.equal(await page(() => Boolean(document.querySelector("#editor-auto-sources [value=openalex]") &&
    document.querySelector("#editor-auto-sources [value=crossref]") &&
    document.querySelector("#editor-browser-sources [value=researchgate]"))), true);
  assert.match(await page(() => document.querySelector("#editor-browser-sources [value=sci_hub]").closest("label").textContent), /DOI/);
  assert.equal(await page(() => document.querySelector("#editor-source-settings").open), false, "Source setup is optional");
  assert.equal(await page(() => document.querySelector("#editor-auto-sources [value=ieee]").checked), true, "Automatic sources are preselected");
  await page(() => {
    const form = document.querySelector("#library-form");
    form.elements.name.value = "Load-Pull";
    for (const box of form.querySelectorAll("[data-source-choice]")) {
      if (box.checked !== ["ieee", "sci_hub"].includes(box.value)) box.click();
    }
    form.querySelector("#save-library").click();
  });
  await until(() => page(() => !document.querySelector("#library-dialog").open), "saving a source without a phrase");
  assert.equal(await page(() => document.querySelector("#run-library").hidden), true);
  const first = await page(async () => (await (await fetch("/api/libraries")).json())[0]);
  assert.deepEqual(first.keywords, []);
  assert.deepEqual(first.sources, [{kind: "ieee"}]);
  assert.deepEqual(first.browser_sources, [{kind: "sci_hub"}]);
  assert.equal(first.next_search_at, null);

  await click("#edit-library");
  await until(() => page(() => document.querySelector("#library-dialog").open), "editing the saved library");
  await click("#editor-schedule summary");
  assert.match(await page(() => document.querySelector("#editor-schedule").innerText), /Отсчитывается после завершения/);
  await page(() => {
    const form = document.querySelector("#library-form");
    form.elements.keywords.value = ["load-pull", ...Array.from({length: 15}, (_, n) => "Scope test " + n)].join("\n");
    form.elements.keywords.dispatchEvent(new Event("input", {bubbles: true}));
    form.elements.all_history.click();
    form.querySelector("#save-library").click();
  });
  await until(() => page(() => !document.querySelector("#library-dialog").open), "saving more than 12 phrases");
  await until(() => page(() => document.querySelector("#stat-full-text").textContent.trim() === "1"), "automatic PDF recovery and text extraction", 27000);
  assert.equal(await page(() => document.querySelector("#stat-articles").textContent.trim()), "1");
  await until(() => page(() => document.querySelector("#run-text-status").innerText.includes("Scope test 0")),
    "slow source and phrase visible while a cached PDF is already saved");
  await click("#show-runs");
  await until(() => page(() => document.querySelector("#runs").innerText.includes("Автоматически сохранено PDF за время поиска 1")),
    "live journal includes the background download");
  assert.match(await page(() => document.querySelector("#runs-file-summary").innerText), /с локальным файлом 1/);
  await until(() => page(() => document.querySelector("#run-download-status").innerText.includes("скачано 1 из 1")),
    "explicit download progress with queue counts");
  await page(() => document.querySelector("#runs-dialog").close());
  await until(() => page(() => document.querySelector("#run-meta").textContent.includes("Следующий поиск")), "search finishes");

  for (const width of [1167, 1024, 390]) {
    await cdp("Emulation.setDeviceMetricsOverride", {width, height: 800, deviceScaleFactor: 1, mobile: false});
    const layout = await page(() => {
      const title = document.querySelector("#library-name");
      const titleRange = document.createRange();
      titleRange.selectNodeContents(title);
      const header = title.closest(".library-header").getBoundingClientRect();
      return {
        titleLines: titleRange.getClientRects().length,
        fits: [...document.querySelectorAll(".library-header button:not([hidden])")]
          .every((button) => button.getBoundingClientRect().right <= header.right),
        scrollWidth: document.documentElement.scrollWidth,
      };
    });
    assert.equal(layout.titleLines, 1, `Load-Pull must stay readable at ${width}px`);
    assert.ok(layout.fits && layout.scrollWidth <= width, `All actions must fit at ${width}px`);
  }
  await cdp("Emulation.clearDeviceMetricsOverride");

  await until(() => page(() => Boolean(document.querySelector(".article-open"))), "collected article in the catalog");
  await page(() => {
    const scope = document.querySelector("#scope-filter");
    scope.value = "all";
    scope.dispatchEvent(new Event("change", {bubbles: true}));
  });
  await click("#full-text-only");
  assert.equal(await page(() => document.querySelector("#scope-filter").value), "full_text");
  assert.match(await page(() => document.querySelector("#export-jsonl").href), /\?full_text=1$/);
  await click("#full-text-only");
  assert.equal(await page(() => document.querySelector("#scope-filter").value), "all");
  await until(() => page(() => Boolean(document.querySelector(".article-open"))), "catalog after removing filter");
  await click(".article-open");
  await until(() => page(() => document.querySelector("#preview-text").textContent.includes("10 GHz")), "extracted article text");
  assert.equal(await page(() => document.querySelector("#preview-pdf").hidden), false);
  assert.equal(await page(() => decodeURIComponent(new URL(document.querySelector("#doi-web-links a").href).pathname)),
    "/10.1000/rf-load-pull", "Enabled Sci-Hub browser link represents the article DOI");
  const citedText = await page(async (libraryId) => {
    const articleId = Number(document.querySelector(".article-open").dataset.article);
    const response = await fetch("/mcp", {
      method: "POST",
      headers: {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
      body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call",
        params: {name: "read_article", arguments: {library_id: libraryId, article_id: articleId, page: 1}}}),
    });
    if (!response.ok) throw new Error("MCP returned " + response.status);
    const payload = await response.json();
    return JSON.parse(payload.result.content[0].text).passages.map((passage) => passage.text).join("\n");
  }, first.id);
  assert.match(citedText, /10 GHz/);
  console.log("Browser workflow passed: source selection, explicit phrases, scheduler, PDF, full text and MCP.");
} finally {
  conn?.close();
  chrome.kill();
  await new Promise((resolve) => {
    if (chrome.exitCode !== null || chrome.signalCode || spawnError) resolve();
    else chrome.once("exit", resolve);
  });
  await rm(profile, {recursive: true, force: true, maxRetries: 6, retryDelay: 150}).catch((error) => {
    if (error.code !== "EBUSY" && error.code !== "EPERM") throw error;
  });
}
