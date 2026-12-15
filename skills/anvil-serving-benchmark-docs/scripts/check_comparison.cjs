// Browser check for benchmark publication. Use the browser owner's locked Playwright dev dependency.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const {createRequire} = require("node:module");
const os = require("node:os");
const path = require("node:path");
const {parseArgs} = require("node:util");

const root = path.resolve(__dirname, "../../..");
const {values, positionals} = parseArgs({
  options: {port: {type: "string"}, live: {type: "boolean"}, "finding-only": {type: "boolean"}},
  allowPositionals: true,
});
assert(!(values.live && values.port !== undefined), "Choose --live or a local --port");
const port = values.port ?? "8765";
assert(/^[1-9][0-9]{0,4}$/.test(port) && Number(port) <= 65535, "Invalid preview port");
const origin = values.live ? "https://anvilserving.com" : new URL("http://127.0.0.1:" + port).origin;
// Use stable, aligned controls even when a smaller GPU group leads the catalog.
const controls = ["qwen4.4096.1.unique", "inkling.4096.1.unique", "glm-az.4096.1.unique"];
const compare = new URL("/benchmarks/compare/", origin);
for (const id of controls) compare.searchParams.append("run", id);
const catalog = JSON.parse(fs.readFileSync(path.join(root, "docs/benchmarks/comparison-sources.json")));
const numberKeys = ["decode_tok_s_p50", "throughput_tok_s", "effective_prefill_tok_s_p50",
  "ttft_p50_ms", "e2e_p50_ms", "prompt_tokens_p50", "completion_tokens_p50"];

function expectedReport(file) {
  const source = path.relative(path.join(root, "docs/findings"), path.resolve(file)).split(path.sep).join("/");
  const entry = Object.entries(catalog).find(([, p]) => p.files.some(f => p.folder + "/" + f === source));
  assert(entry, "Missing comparison entry for " + source);
  const [key, profile] = entry;
  const raw = JSON.parse(fs.readFileSync(file));
  assert.equal(raw.model, profile.model, source);
  assert(raw.performance_eligible === true && raw.completed === raw.requests, source);
  return {source, key, profile, raw, finding: source.split("/")[0].replace(/-evidence$/, ""),
    id: [key, raw.context_tokens, raw.concurrency, raw.prompt_cache_mode].join(".")};
}

async function openPreview(page, url, width, height, dark) {
  await page.setViewportSize({width, height});
  const scheme = dark ? "slate" : "default";
  await page.goto(url);
  // Material remembers the selected palette across navigations.
  if (await page.locator("body").getAttribute("data-md-color-scheme") !== scheme) {
    await page.locator('[data-md-component="palette"] label:visible').click();
  }
  await page.waitForSelector('body[data-md-color-scheme="' + scheme + '"]');
}

async function inspect(page, directory, name, selector) {
  await page.evaluate(() => document.fonts.ready);
  const failures = await page.evaluate(() => {
    const problems = [];
    if (document.documentElement.scrollWidth > innerWidth + 1) problems.push("page overflow");
    for (const node of document.querySelectorAll("#compare :is(button,select,th,td,strong,small),.av-metrics :is(dt,dd)")) {
      if (!node.clientWidth) continue;
      if (parseFloat(getComputedStyle(node).fontSize) < 13) problems.push("small type: " + node.tagName);
      if (node.scrollWidth > node.clientWidth + 1 && node.tagName !== "SELECT") {
        problems.push("clipping: " + node.innerText.slice(0, 45));
      }
    }
    for (const title of document.querySelectorAll("#compare-scroll thead strong")) {
      const button = title.closest("th").querySelector("button").getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(title);
      if ([...range.getClientRects()].some(r => r.right > button.left && r.top < button.bottom && r.bottom > button.top)) {
        problems.push("remove button overlaps " + title.textContent);
      }
    }
    return problems;
  });
  await page.evaluate(() => scrollTo(0, 0));
  await page.locator(selector).first().evaluate(n => scrollBy(0, n.getBoundingClientRect().top - 115));
  // Let the sticky navigation finish switching titles after scrolling.
  await page.waitForTimeout(300);
  await page.screenshot({path: path.join(directory, name + ".png")});
  assert.deepEqual(failures, [], name + " layout");
}

async function checkRun(page, target) {
  const {key, profile, id, raw, source, finding} = target;
  await page.selectOption("#compare-hardware", profile.gpu);
  const remove = page.locator(".compare-remove");
  for (let count = await remove.count(); count; count--) await remove.first().click();
  assert(await page.locator("#compare-scroll").isHidden());
  await page.selectOption("#compare-add", key);
  await page.selectOption("#compare-scroll select", id);
  assert.equal(await page.locator("#compare-scroll strong").innerText(), profile.name);
  assert.equal(await page.locator("#compare-scroll thead th:not(:first-child) small").textContent(), profile.setup);
  const links = await page.locator("#compare-scroll td a").evaluateAll(nodes => nodes.map(n => n.href));
  assert.deepEqual(links, [origin + "/findings/" + finding + "/", origin + "/findings/" + source]);
  const response = await page.request.get(links[1]);
  assert.equal(response.status(), 200);
  assert.deepEqual(await response.json(), raw, "Served report differs from " + source);
  const cells = await page.locator("#compare-scroll td").allTextContents();
  assert(cells.length >= 8 && cells.slice(0, 8).every(cell => cell.trim()), "Missing metric for " + source);
  const expected = numberKeys.map(k => raw.metrics[k]).concat(raw.requests);
  expected.forEach((value, i) => {
    assert(Number.isFinite(value) && Math.abs(Number(cells[i].replaceAll(",", "")) - value) <= 0.005001,
      source + " mismatched " + (numberKeys[i] || "requests"));
  });
  const details = [
    raw.prompt_cache_mode,
    raw.response_words ? raw.response_words + " words" : "Natural length",
    raw.max_tokens.toLocaleString("en-US") + " tokens",
    raw.serve_flags.reasoning_effort || raw.serve_flags.thinking_mode,
  ];
  if (profile.note) details.push(profile.note);
  assert.deepEqual(cells.slice(8, -1), details, "Configuration differs from " + source);
  const peer = await page.locator("#compare-add option").nth(1).count();
  if (peer) {
    await page.selectOption("#compare-add", {index: 1});
    assert.equal(await page.locator(".compare-remove").count(), 2);
    assert.equal(await page.locator("#compare-scroll select").first().inputValue(), id);
  }
}

async function checkControls(page, directory, width) {
  const remove = page.locator(".compare-remove");
  const bars = page.locator(".compare-bar");
  assert.equal(await remove.count(), 3);
  assert.equal(await bars.count(), 15);
  const selected = page.locator("#compare-scroll select");
  assert.deepEqual(await selected.evaluateAll(list => list.map(n => n.value)), controls);
  await selected.first().selectOption("qwen4.4096.2.unique");
  assert.equal(await bars.count(), 0);
  assert.match(await page.locator("#compare-state").innerText(), /differ/);
  for (const count of [4, 5]) {
    await page.selectOption("#compare-add", {index: 1});
    assert.equal(await remove.count(), count);
  }
  assert(await page.isDisabled("#compare-add"));
  if (width === 390 || width === 1440) await inspect(page, directory, width + "-five", "#compare-scroll");
  await page.click("#compare-share");
  await page.waitForFunction(() => document.querySelector("#compare-feedback").textContent.includes("copied"));
  const shared = await page.evaluate(() => navigator.clipboard.readText());
  assert.equal(shared, page.url());
  const runs = new URL(shared).searchParams.getAll("run");
  assert.equal(runs.length, 5);
  if (width === 390) {
    await page.context().clearPermissions();
    await page.context().grantPermissions([], {origin});
    await page.click("#compare-share");
    await page.waitForFunction(() => document.querySelector("#compare-feedback").textContent.includes("address bar"));
    assert.equal(page.url(), shared);
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"], {origin});
  }
  await page.goto(shared);
  assert.deepEqual(await page.locator("#compare-scroll select").evaluateAll(list => list.map(n => n.value)), runs);
  await remove.last().click();
  assert.equal(await remove.count(), 4);
  assert(!await page.isDisabled("#compare-add"));
  await page.focus("#compare-reset");
  await page.keyboard.press("Enter");
  assert.equal(await remove.count(), 3);
  assert(!await page.isDisabled("#compare-add"));
}

async function main() {
  assert(positionals.length, "Supply expected report paths, or --finding-only with a dated finding slug");
  const reports = values["finding-only"] ? [] : positionals.map(expectedReport);
  const findings = new Set(reports.length ? reports.map(r => r.finding) : positionals);
  for (const slug of findings) assert(/^\d{4}-\d\d-\d\d-[a-z0-9.-]+$/.test(slug), "Invalid finding slug");
  if (values["finding-only"]) {
    for (const profile of Object.values(catalog)) {
      const slug = profile.folder.split("/")[0].replace(/-evidence$/, "");
      assert(!findings.has(slug), "Supply the expected comparison reports for " + slug);
    }
  }
  const {chromium} = createRequire(path.join(root, "browser_owner/package.json"))("playwright");
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "benchmark-qa-"));
  console.log("Screenshots for visual review", directory);
  const browser = await chromium.launch();
  try {
    const errors = new Set();
    const page = await browser.newPage({hasTouch: true});
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"], {origin});
    page.setDefaultTimeout(10000);
    page.on("pageerror", error => errors.add(error.message));
    page.on("response", response => {
      const url = new URL(response.url());
      if (response.status() >= 400 && url.origin === origin) errors.add(response.status() + " " + url.pathname);
    });
    page.on("console", message => {
      if (!["error", "warning"].includes(message.type())) return;
      const text = message.text().slice(0, 180);
      // Material fetches optional repository badges under GitHub's anonymous quota.
      const repository = "https://api.github.com/repos/fakoli/anvil-serving";
      const optionalBadge = [repository, repository + "/releases/latest"].includes(message.location().url)
        && /^Failed to load resource: .*status of (403|429)\b/.test(text);
      if (optionalBadge) console.warn("GitHub badge unavailable:", text);
      else if (message.type() === "error") errors.add(text);
      else console.warn(text);
    });
    for (const width of [390, 1440, 320, 430, 768, 1024, 1280]) {
      await openPreview(page, compare.href, width, 940, [320, 768, 1440].includes(width));
      await checkControls(page, directory, width);
      await inspect(page, directory, width + "-compare", "#compare-scroll");
      if (width !== 390 && width !== 1440) continue;
      for (const report of reports) {
        await checkRun(page, report);
        await inspect(page, directory, width + "-" + report.id, "#compare-scroll");
      }
      for (const slug of findings) {
        const response = await page.goto(origin + "/findings/" + slug + "/");
        assert.equal(response.status(), 200);
        await inspect(page, directory, width + "-" + slug, "article h1");
      }
    }
    for (const width of [320, 1440]) {
      await openPreview(page, origin + "/benchmarks/results/", width, 960, width === 1440);
      await page.waitForSelector("#benchmark-tradeoff svg.marks");
      await page.waitForSelector("#benchmark-ttft svg.marks");
      const menu = page.locator("#benchmark-tradeoff summary");
      await menu.click();
      assert(await page.locator("#benchmark-tradeoff .vega-actions").isVisible());
      await menu.click();
      await page.locator(".av-filter").fill("Metric cards");
      const visible = await page.locator("#benchmark-records tbody tr:visible").allTextContents();
      assert(visible.length && visible.every(row => row.includes("Metric cards")));
      await inspect(page, directory, width + "-results", "#benchmark-explorer");
    }
    assert.deepEqual([...errors], []);
    console.log("Browser checks passed", origin, "Reports", reports.length, "Findings", findings.size);
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
