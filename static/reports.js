(() => {
  const button = document.getElementById("reports-button");
  const dialog = document.getElementById("reports-dialog");
  if (!button || !dialog) {
    return;
  }
  const closeButton = document.getElementById("close-reports-dialog");
  const tableSelect = document.getElementById("report-table");
  const dateSelect = document.getElementById("report-date");
  const amountSelect = document.getElementById("report-amount");
  const periodSelect = document.getElementById("report-period");
  const excelButton = document.getElementById("download-excel");
  const pdfButton = document.getElementById("download-pdf");
  const exportCsvButton = document.getElementById("export-csv");
  const exportXlsxButton = document.getElementById("export-xlsx");
  const statusLine = document.getElementById("reports-status");

  const DATE_TYPE = /DATE|TIMESTAMP/i;
  const NUMBER_TYPE = /INT|NUMERIC|NUMBER|DECIMAL|FLOAT|DOUBLE|REAL|MONEY/i;

  const summaryButton = document.getElementById("show-summary");
  const summaryBox = document.getElementById("report-summary");
  const highlightList = document.getElementById("report-highlights");
  const recommendationList = document.getElementById("report-recommendations");

  let tables = [];
  let summaryVersion = 0;
  let busy = false;

  function fill(select, names, placeholder) {
    select.replaceChildren();
    if (!names.length) {
      select.append(new Option(placeholder, ""));
      select.disabled = true;
      return;
    }
    select.disabled = false;
    names.forEach((name) => {
      const [value, label] = Array.isArray(name) ? name : [name, name];
      select.append(new Option(label, value));
    });
  }

  function updateButtons() {
    const ready = !busy && tableSelect.value && dateSelect.value && amountSelect.value;
    summaryButton.disabled = !ready;
    excelButton.disabled = !ready;
    pdfButton.disabled = !ready;
    const canExport = !busy && Boolean(tableSelect.value);
    exportCsvButton.disabled = !canExport;
    exportXlsxButton.disabled = !canExport;
  }

  function clearSummary() {
    summaryVersion += 1;
    summaryBox.hidden = true;
    highlightList.replaceChildren();
    recommendationList.replaceChildren();
  }

  function listItem(text, priority) {
    const item = document.createElement("li");
    if (priority) {
      const tag = document.createElement("strong");
      tag.className = `priority priority-${priority}`;
      tag.textContent = `${priority.charAt(0).toUpperCase()}${priority.slice(1)}: `;
      item.append(tag);
    }
    item.append(text);
    return item;
  }

  async function showSummary() {
    if (busy) {
      return;
    }
    busy = true;
    clearSummary();
    updateButtons();
    const version = summaryVersion;
    statusLine.textContent = "Building the summary...";
    try {
      const params = new URLSearchParams({
        table: tableSelect.value, date_column: dateSelect.value, amount_column: amountSelect.value, period: periodSelect.value,
      });
      const response = await fetch(`/insights/summary?${params}`, { cache: "no-store" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(errorText(response, payload));
      }
      if (version !== summaryVersion) {
        return;
      }
      const highlights = payload.highlights.length ? payload.highlights
        : ["No complete periods of data to summarise yet."];
      highlightList.append(...highlights.map((text) => listItem(text)));
      recommendationList.append(...payload.recommendations.map((r) => listItem(r.text, r.priority)));
      summaryBox.hidden = false;
      statusLine.textContent = "";
    } catch (error) {
      if (version === summaryVersion) {
        statusLine.textContent = `Could not build the summary: ${error.message}`;
      }
    } finally {
      busy = false;
      updateButtons();
    }
  }

  function fillColumns() {
    clearSummary();
    const table = tables.find((item) => item.name === tableSelect.value);
    const columns = table ? table.columns : [];
    const option = (c) => [c.name, /\(TEXT\)/.test(c.type) ? `${c.name} (saved as text)` : c.name];
    fill(dateSelect, columns.filter((c) => DATE_TYPE.test(c.type) && !/INTERVAL/i.test(c.type)).map(option),
      "No date column in this table");
    const isKey = (name) => /^id$|_id$/i.test(name);
    const amounts = columns.filter((c) => NUMBER_TYPE.test(c.type) && !/INTERVAL/i.test(c.type));
    fill(amountSelect, [...amounts.filter((c) => !isKey(c.name)), ...amounts.filter((c) => isKey(c.name))].map(option),
      "No numeric column in this table");
    if (table && (dateSelect.disabled || amountSelect.disabled)) {
      statusLine.textContent = "Reports need a table with at least one date column and one number column.";
    } else if (table) {
      statusLine.textContent = "";
    }
    updateButtons();
  }

  async function loadTables() {
    clearSummary();
    statusLine.textContent = "Loading tables...";
    fill(tableSelect, [], "Loading...");
    fill(dateSelect, [], "");
    fill(amountSelect, [], "");
    updateButtons();
    try {
      const response = await fetch("/tables", { cache: "no-store" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(errorText(response, payload));
      }
      tables = payload.tables || [];
      fill(tableSelect, tables.map((t) => t.name), "No tables available");
      statusLine.textContent = tables.length ? "" : "No tables are available to report on.";
      fillColumns();
    } catch (error) {
      tables = [];
      fill(tableSelect, [], "Unavailable");
      statusLine.textContent = `Could not load tables: ${error.message}`;
      fillColumns();
    }
  }

  function errorText(response, payload) {
    const detail = payload && payload.detail;
    if (typeof detail === "string" && detail.trim()) {
      return detail;
    }
    if (response.status === 401) {
      return "Please sign in again.";
    }
    return `The request failed (HTTP ${response.status}).`;
  }

  async function download(mode, kind) {
    if (busy) {
      return;
    }
    busy = true;
    updateButtons();
    const label = { xlsx: "Excel", pdf: "PDF", csv: "CSV" }[kind];
    const noun = mode === "export" ? "export" : "report";
    statusLine.textContent = `Building the ${label} ${noun}...`;
    try {
      const params = new URLSearchParams({ table: tableSelect.value });
      if (mode === "report") {
        params.set("date_column", dateSelect.value);
        params.set("amount_column", amountSelect.value);
        params.set("period", periodSelect.value);
      }
      const path = mode === "export" ? `/insights/export.${kind}` : `/insights/report.${kind}`;
      const response = await fetch(`${path}?${params}`, { cache: "no-store" });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(errorText(response, payload));
      }
      const blob = await response.blob();
      const safeTable = tableSelect.value.replace(/[^\w.-]+/g, "_");
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = mode === "export" ? `${safeTable}.${kind}` : `datamind_report_${safeTable}.${kind}`;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(link.href), 10000);
      statusLine.textContent = `${label} ${noun} downloaded.`;
    } catch (error) {
      statusLine.textContent = `Could not build the ${label} ${noun}: ${error.message}`;
    } finally {
      busy = false;
      updateButtons();
    }
  }

  button.addEventListener("click", () => {
    statusLine.textContent = "";
    dialog.showModal();
    loadTables();
  });
  closeButton.addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) {
      dialog.close();
    }
  });
  tableSelect.addEventListener("change", fillColumns);
  [dateSelect, amountSelect, periodSelect].forEach((select) => select.addEventListener("change", () => {
    clearSummary();
    statusLine.textContent = "";
    updateButtons();
  }));
  summaryButton.addEventListener("click", showSummary);
  excelButton.addEventListener("click", () => download("report", "xlsx"));
  pdfButton.addEventListener("click", () => download("report", "pdf"));
  exportCsvButton.addEventListener("click", () => download("export", "csv"));
  exportXlsxButton.addEventListener("click", () => download("export", "xlsx"));
})();
