/* DataMind agent animations for the chat screen. Watches the page; app.js is unchanged. */
(() => {
  const drone = (mood = "", extra = "") => `<svg class="ag ${mood}" viewBox="0 0 160 110" aria-hidden="true"><g class="ag-bob">
    <path d="M54 48C39 47 31 39 22 25L10 15M106 48C121 47 129 39 138 25L150 15" class="ag-arm"/>
    <path d="M8 13Q20 5 34 12M126 12Q140 5 152 13" class="ag-wing"/>
    <ellipse class="ag-rotor" cx="21" cy="13" rx="15" ry="4"/><ellipse class="ag-rotor" cx="139" cy="13" rx="15" ry="4"/>
    <g class="ag-head"><rect x="48" y="27" width="64" height="56" rx="25" class="ag-shell"/>
    <rect x="57" y="38" width="46" height="27" rx="13" fill="#08162b"/>
    <g class="ag-eyes">${mood === "sad"
      ? '<path d="M66 47l8 8m0-8l-8 8M86 47l8 8m0-8l-8 8" class="ag-line"/>'
      : '<ellipse cx="70" cy="51" rx="4" ry="6"/><ellipse cx="90" cy="51" rx="4" ry="6"/>'}</g></g>${extra}</g></svg>`;
  const shield = '<path class="ag-shield" d="M84 46l16-6 16 6v14q-3 18-16 24-13-6-16-24z"/><path d="M93 61l5 5 10-11" class="ag-line"/>';
  const crack = '<path class="ag-crack" d="M92 52l8 9-7 8 9 10-5 8"/>';
  const make = (cls, html) => Object.assign(document.createElement("div"), { className: cls, innerHTML: html });

  // 6. Empty chat: the agent hovers and looks down while you type.
  const mark = document.querySelector(".welcome-mark");
  if (mark) mark.replaceWith(make("ag-welcome", drone()));
  const input = document.getElementById("message");
  input?.addEventListener("input", () => document.body.classList.toggle("ag-typing", !!input.value));

  function decorate(root) {
    if (root.nodeType !== 1) return;
    const all = (selector) => [...(root.matches(selector) ? [root] : []), ...root.querySelectorAll(selector)];

    // 2. Rows slide in one by one (the first 12; the rest appear together).
    all(".result-table tbody tr").forEach((row, i) => row.style.setProperty("--i", Math.min(i, 12)));

    // 3. Confirmation: the agent guards the card until you decide.
    all(".approval-card:not([data-ag])").forEach((card) => {
      card.dataset.ag = "1"; // a node can be reported twice
      const guard = make("ag-guard", drone("", shield));
      card.prepend(guard);
      const result = card.querySelector(".approval-result");
      new MutationObserver((_, observer) => {
        if (!result.textContent) return;
        guard.remove();
        observer.disconnect();
      }).observe(result, { childList: true });
    });

    // 5. Errors: a tilted agent with a crack.
    all(".message.assistant .message-text:not([data-ag])").forEach((text) => {
      text.dataset.ag = "1";
      if (/^(I couldn't|Could not)/.test(text.textContent)) text.before(make("ag-error", drone("sad", crack)));
    });
  }
  const messages = document.getElementById("messages");
  new MutationObserver((changes) => changes.forEach((c) => c.addedNodes.forEach(decorate)))
    .observe(messages, { childList: true, subtree: true });
  decorate(messages);

  // 4. Import: blocks drop into the database, then a tick.
  const status = document.getElementById("import-status");
  if (status) {
    const loader = make("ag-import", '<span class="ag-db"><i></i><i></i><i></i></span><b></b><b></b><b></b><em>✓</em>');
    loader.hidden = true;
    status.before(loader);
    new MutationObserver(() => {
      const text = status.textContent;
      if (text.startsWith("Creating the table")) {
        loader.hidden = false;
        loader.classList.remove("done");
      } else if (!loader.hidden && text && !/failed|could not/i.test(text)) {
        loader.classList.add("done");
      } else {
        loader.hidden = true;
      }
    }).observe(status, { childList: true });
  }
})();
