"use strict";

window.loadEnvironment = (() => {
  const byId = name => document.getElementById("env-" + name);
  const labels = { tools: "工具版本", applications: "应用", configs: "配置摘要", extensions: "VS Code 扩展",
    formulae: "Homebrew 软件包", casks: "Homebrew Cask", broken_links: "失效链接", pythons: "Python 运行时", nvm: "nvm 版本目录",
    distribution: "系统发行版", "dpkg-query": "Debian 软件包", rpm: "RPM 软件包", pacman: "Pacman 软件包",
    jdks: "Java 运行时", system: "系统" };
  const label = key => Object.hasOwn(labels, key) ? labels[key] : key;
  const option = (value, text) => new Option(text, value);
  let sections = {}, request = 0;

  function table(target, headers, rows, empty) {
    if (!rows.length) {
      target.textContent = empty;
      return;
    }
    const el = document.createElement("table");
    const head = el.createTHead().insertRow();
    headers.forEach(text => {
      const th = document.createElement("th");
      th.textContent = text;
      head.append(th);
    });
    const body = el.createTBody();
    rows.forEach(values => {
      const row = body.insertRow();
      values.forEach(value => { row.insertCell().textContent = value ?? "—"; });
    });
    target.replaceChildren(el);
  }

  function renderInventory() {
    const category = byId("category").value;
    const query = byId("search").value.toLowerCase().trim();
    const rows = Object.entries(sections[category] || {}).filter(
      pair => pair.join(" ").toLowerCase().includes(query));
    table(byId("inventory"), ["名称", category === "configs" ? "SHA-256" : "版本或状态"],
      rows, query ? "没有符合条件的记录" : "这一分类暂无记录");
  }

  function render({history, snapshot, decisions, diff}) {
    table(byId("decisions"), ["项目", "选择", "备注"],
      decisions.map(d => [d.name, d.decision, d.note]), "暂无已记录的决策");
    byId("data").hidden = !snapshot;
    if (!snapshot) {
      byId("message").textContent = "还没有快照。复制采集命令，在工作空间终端执行后刷新，或用 env import 导入旧档案。";
      return;
    }
    const warnings = [...new Set(diff?.warnings || snapshot.warnings)];
    if (diff?.uncompared.length) warnings.push("两份快照覆盖范围不同，已跳过 " + diff.uncompared.map(label).join("、"));
    byId("message").textContent = warnings.join(" · ");
    const options = history.map(h => option(h.id, h.collected_at.replace("T", " ").slice(0, 19)
      + (h.source === "legacy" ? " · 导入" : "") + " · " + h.id.slice(0, 6)));
    byId("snapshot").replaceChildren(...options);
    byId("snapshot").value = snapshot.id;
    byId("base").replaceChildren(option("", "不对比"),
      ...options.filter(o => o.value !== snapshot.id).map(o => o.cloneNode(true)));
    byId("base").value = diff?.from || "";
    sections = snapshot.sections;
    const stats = [["系统", (snapshot.platform === "Darwin" ? "macOS" : snapshot.platform) + " " + snapshot.release],
      ["架构", snapshot.architecture], ["工具", Object.keys(sections.tools).length],
      ["已存快照", history.length], ["决策", decisions.length]];
    byId("stats").replaceChildren(...stats.map(([title, value]) => {
      const card = document.createElement("div");
      card.className = "kpi-card";
      card.innerHTML = '<div class="kpi-label"></div><div class="kpi-value"></div>';
      card.firstChild.textContent = title;
      card.lastChild.textContent = value;
      return card;
    }));
    const changes = byId("changes");
    changes.hidden = !diff;
    if (diff) {
      const kinds = { added: "新增", removed: "移除", changed: "变更" };
      table(changes, ["变化", "分类", "名称", "基准值", "选中值"], diff.changes.map(
        d => [kinds[d.kind], label(d.section), d.name, d.before, d.after]), "可对比的条目没有变化");
      const title = document.createElement("h3");
      title.textContent = "相对基准的变化 · " + diff.changes.length;
      changes.prepend(title);
    }
    const category = byId("category"), previous = category.value;
    category.replaceChildren(...Object.keys(sections).map(
      k => option(k, label(k) + " · " + Object.keys(sections[k]).length)));
    category.value = Object.hasOwn(sections, previous) ? previous : "tools";
    renderInventory();
  }

  async function load(id = "", base = "") {
    const token = ++request;
    try {
      const query = new URLSearchParams({id, base: base === id ? "" : base});
      const data = await api("/api/environment?" + query);
      if (token === request) render(data);
    } catch (error) {
      if (token !== request) return;
      byId("data").hidden = true;
      byId("message").textContent = error.message;
    }
  }

  byId("search").addEventListener("input", renderInventory);
  byId("category").addEventListener("change", renderInventory);
  for (const selector of ["snapshot", "base"]) {
    byId(selector).addEventListener("change", () => load(byId("snapshot").value, byId("base").value));
  }
  byId("refresh").addEventListener("click", () => load());
  byId("copy").addEventListener("click", event => copyWithFeedback(event, cliPrefix() + " env collect"));
  return load;
})();
