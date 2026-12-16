(function initCapabilities() {
  const el = id => document.getElementById("cap-" + id);
  const labels = { always: "常驻", demand: "按需", off: "停用", inherit: "继承" };
  const expanded = new Set();
  let data, scope = {}, visible = [], editing = "";
  const options = (rows, value) => rows.map(([k, label]) =>
    `<option value="${esc(k)}" ${k === value ? "selected" : ""}>${esc(label)}</option>`).join("");
  const origin = key => key === "default" ? "默认按需" : key === "global" ? "全局默认" :
    ({ group: "项目组", project: "项目", task: "任务" })[key.split(":")[0]] + " · " + key.slice(key.indexOf(":") + 1);
  const selected = () => Array.from(el("rows").querySelectorAll("input:checked"), input => input.value);
  const dialog = el("dialog");

  function notice(message = "", warn = false) {
    el("notice").textContent = message;
    el("notice").hidden = !message;
    el("notice").classList.toggle("warn", warn);
  }

  async function load(next = scope) {
    const request = new URLSearchParams(next);
    try {
      data = await api("/api/capabilities?" + request);
      scope = next;
      const scopes = [["", "全局默认", ""], ...data.groups.map(group => [
        group, group, data.projects.filter(p => p.group_name === group).length + " 项目"
      ])];
      el("scopes").innerHTML = scopes.map(([key, label, count]) =>
        `<button data-group="${esc(key)}" aria-pressed="${key ? scope.group === key : !Object.keys(scope).length}">
          <small>${esc(count)}</small>${esc(label)}</button>`).join("");
      el("project").innerHTML = options([["", "选择项目"], ...data.projects.map(p => [p.key, p.display_name])], scope.project);
      el("task").innerHTML = options([["", "选择任务"], ...data.tasks.map(t => [t.id, `${t.id} · ${t.title}`])], scope.task);
      el("heading").textContent = data.chain.map(origin).join("  ›  ");
      el("edit").hidden = !scope.group;
      const stats = Object.entries(labels).slice(0, 3).map(([key, label]) =>
        `${label} ${data.items.filter(i => i.mode === key).length}`);
      el("stats").textContent = `共 ${data.items.length} 项　${stats.join("　")}　重复来源 ${data.items.filter(i => i.duplicate).length}`;
      render();
    } catch (error) {
      notice(error.message, true);
    }
  }

  function render() {
    const query = el("search").value.trim().toLowerCase().split(/\s+/);
    const kind = el("kind").value, filter = el("filter").value;
    visible = data.items.filter(item => (!kind || item.kind === kind)
      && (!filter || (filter === "duplicate" ? item.duplicate : filter === item.mode))
      && query.every(word => [item.key, item.description, ...item.sources].join(" ").toLowerCase().includes(word)));
    const packs = new Map(), singles = [];
    visible.forEach((item, idx) => {
      if (!item.pack) return singles.push(idx);
      if (!packs.has(item.pack)) packs.set(item.pack, []);
      packs.get(item.pack).push(idx);
    });
    const row = (idx, hidden = false, last = false) => {
      const item = visible[idx];
      const sourceRows = item.sources.map((s, index) => {
        const prefer = item.duplicate && index ? `<button class="btn btn-sm" data-source="${index}">选用此来源</button>` : "";
        const collect = item.external_sources?.includes(s)
          ? `<button class="copy-btn" data-copy="${esc(`${cliPrefix()} capability collect ${item.key} --source "${s}"`)}"
              title="执行后会将此目录移出个人技能目录，保留在本地库中" onclick="handleCopyBtn(event)">复制收纳命令</button>` : "";
        return `<code>${esc(s)}</code>${prefer} ${collect}`;
      }).join("");
      const sources = item.kind === "mcp" ? `<small>${esc(item.clients.join(" · "))}</small>` :
        `<details><summary>${item.duplicate ? `重复来源 ${item.sources.length} 项，首项生效 · ${esc(item.comparison || "")}` : "查看来源"}</summary>${sourceRows}</details>`;
      const rowClass = item.pack ? (last ? "pack-member pack-end" : "pack-member") : "";
      return `<tr data-index="${idx}" class="${rowClass}" ${hidden ? "hidden" : ""}>
        <td><input type="checkbox" aria-label="选择 ${esc(item.key)}" value="${esc(item.key)}"></td>
        <td><span class="cap-type ${item.kind}">${item.kind === "skill" ? "Skill" : item.kind.toUpperCase()}</span><b>${esc(item.name)}</b>
        ${item.external_sources?.length ? '<span class="cap-tag warn">客户端仍可发现</span>' : ""}
        ${item.missing ? '<span class="cap-tag warn">来源缺失</span>' : ""}
        <small>${esc(item.description)}</small>${sources}</td>
        <td><span class="cap-tag ${item.mode}">${labels[item.mode]}</span><small>${esc(origin(item.origin))}${item.via_pack ? " · 能力包" : ""}</small></td>
        <td><select aria-label="${esc(item.key)} 设置">${options(Object.entries(labels), item.override)}</select></td>
      </tr>`;
    };
    const filtering = Boolean(query[0] || filter);
    const packRows = Array.from(packs, ([key, indices]) => {
      const members = data.items.filter(i => i.pack === key);
      const name = key.slice(5);
      const title = name === "agentkit" ? "AgentKit" : name === "lark" ? "Lark" : name;
      const open = filtering || expanded.has(key);
      const partial = indices.length !== members.length;
      const counts = ["always", "demand", "off"].map(mode => {
        const count = members.filter(i => i.mode === mode).length;
        return count ? labels[mode] + " " + count : "";
      }).filter(Boolean).join(" · ");
      const exceptions = members.filter(i => i.override !== "inherit").length;
      return `<tr class="pack-row${open ? " is-open" : ""}">
        <td></td><td><button type="button" data-pack="${esc(key)}" aria-expanded="${open}" ${filtering ? "disabled" : ""}>
          ${open ? "▾" : "▸"}　${esc(title)} <span class="cap-type">能力包</span> ${members.length} 项</button>
          <small>${partial ? "匹配 " + indices.length + " 项，清除筛选后可整包设置" :
            exceptions ? "本层有 " + exceptions + " 项单独设置" : "整包设置也适用于后续新增的同前缀 Skill"}</small></td>
        <td>${counts}</td><td><select data-pack="${esc(key)}" aria-label="${esc(title)} 整包设置" ${partial ? "disabled" : ""}>
          ${exceptions ? '<option disabled selected>单独设置</option>' : ""}
          ${options(Object.entries(labels), exceptions ? "" : members[0].pack_override)}</select></td></tr>` +
        indices.map((i, pos) => row(i, !open, pos === indices.length - 1)).join("");
    });
    el("rows").innerHTML = [...packRows, ...singles.map(i => row(i))].join("") || `<tr><td colspan="4" style="text-align:center;padding:44px 0;color:var(--muted)">
      ${data.items.length ? "没有匹配的能力" : "还没有登记能力。点击「登记能力」扫描本机 Skill 或查看导入命令。"}
      </td></tr>`;
    updateSelection();
  }

  function updateSelection() {
    const n = selected().length;
    el("all").checked = n && n === visible.length;
    el("all").indeterminate = n > 0 && n < visible.length;
    el("batch").hidden = !n;
    el("count").textContent = `已选 ${n} 项`;
  }

  async function save(body, next = scope) {
    try {
      const result = await api("/api/capabilities", { method: "POST", body: JSON.stringify(body) });
      dialog.close();
      await load(next);
      const message = body.action === "scan" ? `已登记 ${result.registered} 个 Skill 来源` : "已保存并同步到适用的工作空间";
      notice([message, ...result.warnings].join("\n"), !!result.warnings.length);
    } catch (error) {
      if (dialog.open) toast(error.message, true);
      else notice(error.message, true);
      await load();
    }
  }

  function groupEditor(name) {
    editing = name;
    el("title").textContent = name ? "管理项目组" : "新建项目组";
    el("body").innerHTML = `<label>组名<input name="name" value="${esc(name)}" ${name ? "readonly" : ""} required></label>
      <p>选择成员。每个项目属于一个组，选中其他组的项目会将其移入本组。</p>` +
      data.projects.map(p => `<label class="member"><input type="checkbox" name="member" value="${esc(p.key)}"
        ${p.group_name === name ? "checked" : ""}>${esc(p.display_name)} ${p.group_name ? " · " + esc(p.group_name) : ""}</label>`).join("");
    el("delete").hidden = !name;
    el("save").textContent = "保存分组";
    dialog.showModal();
  }

  el("create").onclick = () => groupEditor("");
  el("edit").onclick = () => groupEditor(scope.group);
  el("add").onclick = () => {
    editing = null;
    el("title").textContent = "登记能力";
    el("delete").hidden = true;
    el("save").textContent = "扫描本机 Skill";
    const cmd = `${cliPrefix()} capability`;
    el("body").innerHTML = `<p>扫描个人目录与本地库，默认按需登记。不会移动原文件。客户端目录中的 Skill 仍可能自动加载。</p>
      <code>${esc(data.library)}</code>
      <p>也可以用 CLI 登记指定目录、MCP 服务或命令。登记后重新进入本页。</p>
      <code>${esc(cmd)} scan "./skills"\n${esc(cmd)} add-mcp docs --file "./docs.json"\n${esc(cmd)} add-cli gh --description "GitHub 工具"</code>
      <p>MCP 文件示例</p><code>{"url":"https://example.com/mcp"}</code>`;
    dialog.showModal();
  };
  el("delete").onclick = () => {
    if (confirm(`删除项目组“${editing}”及其规则？成员将恢复全局默认，项目自己的设置保留。`)) {
      save({ action: "group", name: editing, remove: true }, {});
    }
  };
  el("form").onsubmit = event => {
    event.preventDefault();
    if (editing === null) return save({ action: "scan" });
    const form = new FormData(event.target);
    const name = form.get("name").trim();
    if (!name || (!editing && data.groups.includes(name))) return toast("请输入未使用的组名", true);
    save({ action: "group", name, projects: form.getAll("member") }, { group: name });
  };
  el("close").onclick = () => dialog.close();
  el("sync").onclick = () => save({ action: "sync" });
  function selectScope(next) {
    notice();
    load(next);
  }
  el("scopes").onclick = event => {
    const button = event.target.closest("button");
    if (button) selectScope(button.dataset.group ? { group: button.dataset.group } : {});
  };
  for (const id of ["project", "task"]) {
    el(id).onchange = event => selectScope(event.target.value ? { [id]: event.target.value } : {});
  }
  el("all").onchange = event => {
    el("rows").querySelectorAll("input").forEach(input => input.checked = event.target.checked);
    updateSelection();
  };
  el("rows").onchange = event => {
    const input = event.target;
    if (input.type === "checkbox") return updateSelection();
    const pack = input.dataset.pack;
    if (pack) {
      const overrides = data.items.filter(i => i.pack === pack && i.override !== "inherit").length;
      if (overrides && !confirm(`整包设置将清除本层 ${overrides} 项单独设置，继续吗？`)) return render();
      return save({ action: "set", keys: [pack], mode: input.value, ...scope });
    }
    const item = visible[input.closest("tr").dataset.index];
    save({ action: "set", keys: [item.key], mode: input.value, ...scope });
  };
  el("rows").onclick = event => {
    const toggle = event.target.closest("button[data-pack]");
    if (toggle) {
      const key = toggle.dataset.pack;
      if (expanded.has(key)) expanded.delete(key);
      else expanded.add(key);
      const checked = new Set(selected());
      render();
      el("rows").querySelectorAll("input").forEach(input => input.checked = checked.has(input.value));
      return updateSelection();
    }
    const button = event.target.closest("button[data-source]");
    if (!button) return;
    const item = visible[button.closest("tr").dataset.index];
    save({ action: "prefer", key: item.key, source: item.sources[button.dataset.source] });
  };
  el("batch").onclick = event => {
    if (event.target.dataset.mode) save({ action: "set", keys: selected(), mode: event.target.dataset.mode, ...scope });
  };
  for (const id of ["search", "kind", "filter"]) el(id).oninput = render;
  window.loadCapabilities = () => load();
})();
