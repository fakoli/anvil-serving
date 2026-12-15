// The static build supplies a reviewed list. URL parameters can only select its runs.
(() => {
  const profiles = JSON.parse(document.getElementById("compare-data").textContent);
  const hardware = document.getElementById("compare-hardware");
  const add = document.getElementById("compare-add");
  const state = document.getElementById("compare-state");
  const scroll = document.getElementById("compare-scroll");
  const table = scroll.querySelector("table");
  const limit = 5;
  const format = number => number.toLocaleString("en-US", {maximumFractionDigits: 2});
  const title = profile => profile.name + " · " + profile.setup;
  const shape = run => [run.context, run.concurrency, run.cache, run.words].join("/");
  const requestedRuns = new URL(location.href).searchParams.getAll("run");
  let selected = [];

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  for (const gpu of new Set(profiles.map(profile => profile.gpu))) {
    hardware.add(new Option(gpu, gpu));
  }
  const available = () => profiles.filter(profile => profile.gpu === hardware.value);
  function choose(profile) {
    const reference = selected[0]?.run;
    const run = profile.runs.find(r => reference && shape(r) === shape(reference))
      || profile.runs.find(r => r.context === reference?.context && r.concurrency === reference.concurrency)
      || profile.runs[0];
    selected.push({profile, run});
  }
  function defaults() {
    selected = [];
    available().slice(0, 3).forEach(choose);
    scroll.scrollLeft = 0;
  }

  function column({profile, run}, index) {
    const head = element("th");
    head.scope = "col";
    const remove = element("button", "×", "compare-remove");
    remove.setAttribute("aria-label", "Remove " + title(profile));
    remove.onclick = () => {
      selected.splice(index, 1);
      render();
      add.focus({preventScroll: true});
    };
    const picker = element("select");
    picker.setAttribute("aria-label", "Run for " + title(profile));
    for (const sample of profile.runs) {
      const cache = profile.runs.some(other => other !== sample && sample.context === other.context
        && other.concurrency === sample.concurrency) ? " · " + sample.cache : "";
      picker.add(new Option(format(sample.context) + " · C" + sample.concurrency + cache, sample.id));
    }
    picker.value = run.id;
    picker.onchange = () => {
      selected[index].run = profile.runs[picker.selectedIndex];
      render();
      table.querySelectorAll("select")[index].focus({preventScroll: true});
    };
    const identity = element("div");
    identity.append(element("strong", profile.name), element("small", profile.setup));
    head.append(remove, identity, picker);
    return head;
  }

  function render() {
    const url = new URL(location.href);
    url.searchParams.delete("run");
    for (const {run} of selected) url.searchParams.append("run", run.id);
    history.replaceState(null, "", url);
    const choices = available().filter(p => !selected.some(s => s.profile === p));
    add.disabled = selected.length === limit || choices.length === 0;
    add.replaceChildren(new Option(add.disabled ? "Remove a model to add another" : "Select a configuration…", ""));
    for (const p of choices) add.add(new Option(title(p), p.id));
    const previousOffset = scroll.scrollLeft;
    table.replaceChildren();
    table.style.setProperty("--columns", selected.length);
    scroll.hidden = !selected.length;
    document.getElementById("compare-share").disabled = !selected.length;
    document.getElementById("compare-feedback").textContent = "";
    if (!selected.length) {
      state.classList.remove("mixed");
      state.textContent = "Select a configuration to start comparing.";
      return;
    }

    const same = selected.every(s => shape(s.run) === shape(selected[0].run));
    const chart = selected.length > 1 && same;
    const message = selected.length === 1 ? "Add another model to compare."
      : same ? "Same workload targets. Check output limits and reasoning below."
        : "Workloads differ. Bars are hidden until the targets align.";
    state.replaceChildren(element("strong", selected.length + " of " + limit + " selected"), element("span", message));
    if (selected.length > 2) state.append(element("span", "Swipe to see more models →", "compare-swipe"));
    state.classList.toggle("mixed", !same);

    const row = (label, hint, values, isHeader = false) => {
      const tr = element("tr");
      const heading = element("th", label);
      heading.scope = isHeader ? "col" : "row";
      if (hint) heading.append(element("small", hint));
      tr.append(heading, ...values);
      return tr;
    };
    const header = table.createTHead();
    header.append(row("Configuration", "Context target · concurrency", selected.map(column), true));
    const body = table.createTBody();
    for (const [label, unit] of [
      ["Decode per stream", "tok/s"], ["Aggregate output", "tok/s"],
      ["Effective prefill", "tok/s"], ["First visible text", "ms"], ["End to end", "ms"],
    ]) {
      const values = selected.map(s => s.run.values[label]);
      const peak = Math.max(...values);
      body.append(row(label, unit === "ms" ? "ms · lower is faster" : "tok/s · higher is faster", values.map(value => {
        const cell = element("td", format(value), "compare-value");
        if (chart && peak > 0) {
          const bar = element("span", undefined, "compare-bar");
          bar.style.setProperty("--amount", value / peak * 100 + "%");
          cell.append(bar);
        }
        return cell;
      })));
    }
    function detail(label, value) {
      body.append(row(label, "", selected.map(({run, profile}) => element("td", value(run, profile)))));
    }
    detail("Prompt tokens", r => format(r.values["Prompt length"]));
    detail("Output tokens", r => format(r.completion));
    detail("Requests", r => format(r.requests));
    detail("Prompt sharing", r => r.cache);
    detail("Output target", r => r.words ? r.words + " words" : "Natural length");
    detail("Output limit", r => format(r.limit) + " tokens");
    detail("Reasoning", r => r.reasoning);
    if (selected.some(s => s.profile.note)) detail("Run notes", (_, p) => p.note || "—");
    body.append(row("Evidence", "", selected.map(({profile, run}) => {
      const finding = element("a", profile.finding.slice(0, 10) + " finding");
      finding.href = "../../findings/" + profile.finding + "/";
      const report = element("a", "Source JSON");
      report.href = "../../findings/" + run.source;
      const cell = element("td");
      cell.append(finding, element("br"), report);
      return cell;
    })));
    scroll.scrollLeft = previousOffset;
  }

  hardware.onchange = () => { defaults(); render(); };
  add.onchange = () => {
    const profile = available().find(p => p.id === add.value);
    if (!profile || selected.length >= limit || selected.some(s => s.profile === profile)) return;
    choose(profile);
    render();
    scroll.scrollLeft = scroll.scrollWidth;
    if (add.disabled) table.querySelector("th:last-child select").focus({preventScroll: true});
  };
  document.getElementById("compare-reset").onclick = () => { defaults(); render(); };
  document.getElementById("compare-share").onclick = async () => {
    const feedback = document.getElementById("compare-feedback");
    try {
      const link = new URL(location.pathname, location.origin);
      for (const {run} of selected) link.searchParams.append("run", run.id);
      await navigator.clipboard.writeText(link.href);
      feedback.textContent = "Comparison link copied.";
    } catch {
      feedback.textContent = "Copy the link from your address bar to share this comparison.";
    }
  };

  for (const id of requestedRuns) {
    const profile = profiles.find(p => p.runs.some(r => r.id === id));
    if (!profile || selected.some(s => s.profile === profile)) continue;
    if (!selected.length) hardware.value = profile.gpu;
    if (profile.gpu === hardware.value) selected.push({profile, run: profile.runs.find(r => r.id === id)});
    if (selected.length === limit) break;
  }
  const skipped = requestedRuns.length - selected.length;
  if (!selected.length) defaults();
  render();
  if (skipped) {
    document.getElementById("compare-feedback").textContent = "Some linked runs were unavailable, repeated, or outside the selected hardware or five-model limit.";
  }
})();
