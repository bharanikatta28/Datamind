(() => {
  document.documentElement.dataset.theme = localStorage.getItem("datamind-theme") || "dark";
  const body = document.getElementById("users-body");
  const statusLine = document.getElementById("users-status");
  const form = document.getElementById("add-user");
  const nameInput = document.getElementById("new-name");
  const passwordInput = document.getElementById("new-password");
  const roleSelect = document.getElementById("new-role");

  async function call(method, path, data) {
    const response = await fetch(path, {
      method,
      cache: "no-store",
      headers: data ? { "Content-Type": "application/json" } : {},
      body: data ? JSON.stringify(data) : undefined,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(typeof payload.detail === "string" ? payload.detail
        : `The request failed (HTTP ${response.status}).`);
    }
    return payload;
  }

  function cell(content) {
    const td = document.createElement("td");
    td.append(content);
    return td;
  }

  async function change(action, done) {
    let message = done;
    try {
      await action();
    } catch (error) {
      message = error.message;
    }
    await load();
    statusLine.textContent = message;
  }

  function row(user, roles) {
    const tr = document.createElement("tr");
    let role = user.role;
    let remove = "";
    if (user.source === "database") {
      const path = `/admin/users/${encodeURIComponent(user.username)}`;
      role = document.createElement("select");
      role.setAttribute("aria-label", `Role for ${user.username}`);
      roles.forEach((name) => role.append(new Option(name, name, false, name === user.role)));
      role.addEventListener("change", () => change(
        () => call("PATCH", path, { role: role.value }), `${user.username} is now ${role.value}.`));
      remove = document.createElement("button");
      remove.type = "button";
      remove.className = "header-button";
      remove.textContent = "Remove";
      remove.addEventListener("click", () => {
        if (window.confirm(`Remove ${user.username}?`)) {
          change(() => call("DELETE", path), `${user.username} removed.`);
        }
      });
    }
    tr.append(cell(user.username), cell(role), cell(user.source), cell(remove));
    return tr;
  }

  async function load() {
    try {
      const payload = await call("GET", "/admin/users");
      body.replaceChildren(...payload.users.map((user) => row(user, payload.roles)));
      if (!roleSelect.options.length) {
        payload.roles.forEach((name) => roleSelect.append(new Option(name, name)));
      }
      if (!payload.users.some((user) => user.role === "admin")) {
        roleSelect.value = "admin";
      }
      statusLine.textContent = payload.users.length ? ""
        : "No users yet. Add an admin first; after that everyone must sign in.";
    } catch (error) {
      body.replaceChildren();
      statusLine.textContent = error.message;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const data = { username: nameInput.value, password: passwordInput.value, role: roleSelect.value };
    change(async () => {
      await call("POST", "/admin/users", data);
      form.reset();
    }, `${data.username} added.`);
  });

  load();
})();
