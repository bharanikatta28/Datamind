const conversation = document.getElementById("conversation");
const welcome = document.getElementById("welcome");
const messages = document.getElementById("messages");
const form = document.getElementById("chat-form");
const input = document.getElementById("message");
const sendButton = document.getElementById("send");
const status = document.getElementById("status");
const newChatButton = document.getElementById("new-chat");
const deleteAllChatsButton = document.getElementById("delete-all-chats");
const themeColor = document.getElementById("theme-color");
const settingsButton = document.getElementById("settings-button");
const settingsDialog = document.getElementById("settings-dialog");
const closeSettingsDialogButton = document.getElementById("close-settings-dialog");
const darkModeToggle = document.getElementById("dark-mode-toggle");
const aiAnalysisToggle = document.getElementById("ai-analysis-toggle");
const settingsStatus = document.getElementById("settings-status");
const skipConfirmToggle = document.getElementById("skip-confirm");
const databaseTablesButton = document.getElementById("database-tables-button");
const sidebar = document.getElementById("sidebar");
const sidebarToggleButton = document.getElementById("sidebar-toggle");
const recentChatsToggleButton = document.getElementById("recent-chats-toggle");
const recentChatList = document.getElementById("recent-chat-list");
const recentChatsEmpty = document.getElementById("recent-chats-empty");
const recentChatsStatus = document.getElementById("recent-chats-status");
const chatCacheStatus = document.getElementById("chat-cache-status");
const databaseTablesDialog = document.getElementById("database-tables-dialog");
const closeTablesDialogButton = document.getElementById("close-tables-dialog");
const refreshTablesButton = document.getElementById("refresh-tables-button");
const uploadDataButton = document.getElementById("upload-data-button");
const fileImportDialog = document.getElementById("file-import-dialog");
const closeImportDialogButton = document.getElementById("close-import-dialog");
const fileImportForm = document.getElementById("file-import-form");
const importFileInput = document.getElementById("import-file");
const importSheetLabel = document.getElementById("import-sheet-label");
const importSheetSelect = document.getElementById("import-sheet");
const previewImportButton = document.getElementById("preview-import");
const importStatus = document.getElementById("import-status");
const importPreview = document.getElementById("import-preview");
const importPreviewTitle = document.getElementById("import-preview-title");
const importPreviewCount = document.getElementById("import-preview-count");
const importPreviewTable = document.getElementById("import-preview-table");
const confirmImportButton = document.getElementById("confirm-import");
const cancelImportButton = document.getElementById("cancel-import");
const typingIndicator = document.getElementById("typing-indicator");
const tablesStatus = document.getElementById("tables-status");
const databaseTableList = document.getElementById("database-table-list");

let pendingQuestion = "";
let isSending = false;
let isEditingPrompt = false;
let approvalPending = false;
let isImporting = false;
let isLoadingChat = false;
let chatLoadId = 0;
const storedThreadId = localStorage.getItem("datamind-current-thread");
let threadId = storedThreadId && /^[0-9a-f-]{36}$/i.test(storedThreadId)
  ? storedThreadId
  : crypto.randomUUID();
let recentContext = [];
let activeTranscript = [];
let clarificationAttempts = 0;
let pendingWriteQuestion = "";
let importApprovalToken = "";
let chatCachePromise;

const CHAT_CACHE_NAME = "datamind-chat-cache";
const CHAT_CACHE_VERSION = 1;

function formatApiError(payload, fallback) {
  const detail = payload && payload.detail;
  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (typeof item === "string") {
          return item;
        }
        if (item && typeof item === "object") {
          return item.msg || item.detail || "";
        }
        return "";
      })
      .filter(Boolean);
    if (messages.length) {
      return messages.join(" ");
    }
  }
  return fallback;
}

async function readApiPayload(response) {
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    return response.json();
  }
  const text = await response.text();
  throw new Error(
    text.trim().slice(0, 240) || "The request failed.",
  );
}

function openChatCache() {
  if (!window.indexedDB) {
    return Promise.reject(new Error("This browser does not support local chat history."));
  }
  if (!chatCachePromise) {
    chatCachePromise = new Promise((resolve, reject) => {
      const request = indexedDB.open(CHAT_CACHE_NAME, CHAT_CACHE_VERSION);
      request.onupgradeneeded = () => {
        request.result.createObjectStore("chats", { keyPath: "threadId" });
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => {
        chatCachePromise = null;
        reject(
          request.error || new Error("Could not open local chat history."),
        );
      };
    });
  }
  return chatCachePromise;
}

async function saveChatTranscript() {
  if (!activeTranscript.some((entry) => entry.role === "user")) {
    return;
  }
  const savedThreadId = threadId;
  const entries = JSON.parse(JSON.stringify(activeTranscript));
  const firstQuestion = entries.find((entry) => entry.role === "user");
  const database = await openChatCache();
  await new Promise((resolve, reject) => {
    const transaction = database.transaction("chats", "readwrite");
    transaction.objectStore("chats").put({
      threadId: savedThreadId,
      title: firstQuestion.text,
      updatedAt: Date.now(),
      entries,
      pendingQuestion,
      clarificationAttempts,
    });
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(
      transaction.error || new Error("Could not save this chat on this device."),
    );
    transaction.onabort = () => reject(
      transaction.error || new Error("Saving this chat was interrupted."),
    );
  });
  chatCacheStatus.textContent = "";
}

function scheduleChatSave() {
  saveChatTranscript().catch((error) => {
    chatCacheStatus.textContent =
      `Chat results could not be saved on this device: ${error.message}`;
  });
}

async function readChatTranscript(selectedThreadId) {
  const database = await openChatCache();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction("chats", "readonly");
    const request = transaction.objectStore("chats").get(selectedThreadId);
    request.onsuccess = () => resolve(request.result || null);
    request.onerror = () => reject(
      request.error || new Error("Could not load this chat from this device."),
    );
  });
}

async function deleteChatTranscript(selectedThreadId) {
  const database = await openChatCache();
  await new Promise((resolve, reject) => {
    const transaction = database.transaction("chats", "readwrite");
    transaction.objectStore("chats").delete(selectedThreadId);
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(
      transaction.error || new Error("Could not remove local chat data."),
    );
    transaction.onabort = () => reject(
      transaction.error || new Error("Removing local chat data was interrupted."),
    );
  });
}

async function clearChatTranscripts() {
  const database = await openChatCache();
  await new Promise((resolve, reject) => {
    const transaction = database.transaction("chats", "readwrite");
    transaction.objectStore("chats").clear();
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(
      transaction.error || new Error("Could not clear local chat data."),
    );
    transaction.onabort = () => reject(
      transaction.error || new Error("Clearing local chat data was interrupted."),
    );
  });
}

function applyTheme(theme) {
  const appliedTheme = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = appliedTheme;

  for (const frame of document.querySelectorAll(".chart-frame")) {
    try {
      frame.contentWindow?.postMessage({ datamindTheme: appliedTheme }, "*");
    } catch (error) {
      // A chart may be unloading; it should not interrupt theme changes.
    }
  }

  if (themeColor) {
    themeColor.content = appliedTheme === "dark" ? "#0F172A" : "#F8FAFC";
  }
  try {
    localStorage.setItem("datamind-theme", appliedTheme);
    localStorage.setItem("datamind-theme-preference", appliedTheme);
  } catch (error) {
    // The selected theme still applies for this page view without storage.
  }
}

let savedTheme = "light";
try {
  savedTheme = localStorage.getItem("datamind-theme-preference") ||
    localStorage.getItem("datamind-theme") || "light";
} catch (error) {
  savedTheme = document.documentElement.dataset.theme || "light";
}
applyTheme(savedTheme === "dark" ? "dark" : "light");

function setSwitchState(toggle, stateId) {
  const state = document.getElementById(stateId);
  if (state && toggle) state.textContent = toggle.checked ? "ON" : "OFF";
}

function setSettingsStatus(message, isError = false) {
  if (!settingsStatus) return;
  settingsStatus.textContent = message || "";
  settingsStatus.dataset.state = isError ? "error" : "ok";
}

async function openSettings() {
  if (!settingsDialog) return;

  darkModeToggle.checked = document.documentElement.dataset.theme === "dark";
  setSwitchState(darkModeToggle, "dark-mode-state");

  try {
    if (skipConfirmToggle) {
      skipConfirmToggle.checked = localStorage.getItem("datamind-skip-confirm") === "on";
    }
  } catch (error) {
    if (skipConfirmToggle) skipConfirmToggle.checked = false;
  }
  setSwitchState(skipConfirmToggle, "skip-confirm-state");

  aiAnalysisToggle.checked = false;
  aiAnalysisToggle.disabled = true;
  setSwitchState(aiAnalysisToggle, "ai-analysis-state");
  setSettingsStatus("Loading AI analysis setting...");

  if (typeof settingsDialog.showModal === "function") {
    if (!settingsDialog.open) settingsDialog.showModal();
  } else {
    settingsDialog.setAttribute("open", "");
  }

  try {
    const response = await fetch("/settings", { credentials: "same-origin" });
    const payload = await readApiPayload(response);
    if (!response.ok) throw new Error(formatApiError(payload, "Could not load settings."));
    aiAnalysisToggle.checked = Boolean(payload.allow_ai_analysis);
    aiAnalysisToggle.disabled = !payload.can_manage_ai_analysis;
    setSwitchState(aiAnalysisToggle, "ai-analysis-state");
    setSettingsStatus(payload.can_manage_ai_analysis
      ? "Settings are saved automatically."
      : "Only an administrator can change AI Analysis.");
  } catch (error) {
    aiAnalysisToggle.disabled = true;
    setSettingsStatus(error.message || "Could not load AI Analysis setting.", true);
  }
}

settingsButton?.addEventListener("click", openSettings);
closeSettingsDialogButton?.addEventListener("click", () => {
  if (settingsDialog?.close) settingsDialog.close();
  else settingsDialog?.removeAttribute("open");
});

darkModeToggle?.addEventListener("change", () => {
  applyTheme(darkModeToggle.checked ? "dark" : "light");
  setSwitchState(darkModeToggle, "dark-mode-state");
});

if (skipConfirmToggle) {
  try {
    skipConfirmToggle.checked = localStorage.getItem("datamind-skip-confirm") === "on";
  } catch (error) {
    skipConfirmToggle.checked = false;
  }
  setSwitchState(skipConfirmToggle, "skip-confirm-state");
  skipConfirmToggle.addEventListener("change", () => {
    try {
      localStorage.setItem("datamind-skip-confirm", skipConfirmToggle.checked ? "on" : "off");
    } catch (error) {
      setSettingsStatus("Could not save Skip Confirmation in this browser.", true);
    }
    setSwitchState(skipConfirmToggle, "skip-confirm-state");
  });
}

aiAnalysisToggle?.addEventListener("change", async () => {
  const requestedValue = aiAnalysisToggle.checked;
  aiAnalysisToggle.disabled = true;
  setSettingsStatus("Updating AI Analysis...");
  try {
    const response = await fetch("/settings/ai-analysis", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: requestedValue }),
    });
    const payload = await readApiPayload(response);
    if (!response.ok) throw new Error(formatApiError(payload, "Could not update AI Analysis."));
    aiAnalysisToggle.checked = Boolean(payload.allow_ai_analysis);
    setSettingsStatus(aiAnalysisToggle.checked
      ? "AI Analysis is ON. Selected rows may be sent to the configured AI model."
      : "AI Analysis is OFF. Table rows will not be sent for AI analysis.");
  } catch (error) {
    aiAnalysisToggle.checked = !requestedValue;
    setSettingsStatus(error.message || "Could not update AI Analysis.", true);
  } finally {
    aiAnalysisToggle.disabled = false;
    setSwitchState(aiAnalysisToggle, "ai-analysis-state");
  }
});

function saveCurrentThread() {
  localStorage.setItem("datamind-current-thread", threadId);
}

function setActiveRecentChat() {
  for (const item of recentChatList.querySelectorAll(".recent-chat")) {
    const active = item.dataset.threadId === threadId;
    item.classList.toggle("active", active);
    if (active) {
      item.setAttribute("aria-current", "page");
    } else {
      item.removeAttribute("aria-current");
    }
  }
}

async function loadRecentChats() {
  try {
    const response = await fetch("/chat/threads");
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not load recent chats."));
    }

    recentChatList.replaceChildren();
    const threads = payload.threads || [];
    for (const thread of threads) {
      const entry = document.createElement("div");
      entry.className = "recent-chat-entry";

      const item = document.createElement("button");
      item.type = "button";
      item.className = "recent-chat";
      item.dataset.threadId = thread.thread_id;
      item.title = thread.title || "Untitled chat";
      item.setAttribute("aria-label", thread.title || "Untitled chat");

      const title = document.createElement("span");
      title.className = "recent-chat-title";
      title.textContent = thread.title || "Untitled chat";
      const icon = document.createElement("span");
      icon.className = "recent-chat-icon";
      icon.setAttribute("aria-hidden", "true");
      icon.innerHTML = '<svg class="lucide" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" /> <path d="M3 3v5h5" /> <path d="M12 7v5l4 2" /></svg>';

      item.append(icon, title);
      item.addEventListener("click", () => openRecentChat(thread.thread_id));

      const renameButton = document.createElement("button");
      renameButton.type = "button";
      renameButton.className = "recent-chat-rename";
      renameButton.setAttribute(
        "aria-label",
        `Rename chat: ${thread.title || "Untitled chat"}`,
      );
      renameButton.title = "Rename this chat";
      renameButton.innerHTML = '<svg class="lucide" viewBox="0 0 24 24" aria-hidden="true"><path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z" /> <path d="m15 5 4 4" /></svg>';
      renameButton.addEventListener("click", (event) => {
        event.stopPropagation();
        renameRecentChat(thread.thread_id, thread.title || "Untitled chat");
      });

      const deleteButton = document.createElement("button");
      deleteButton.type = "button";
      deleteButton.className = "recent-chat-delete";
      deleteButton.setAttribute(
        "aria-label",
        `Delete chat: ${thread.title || "Untitled chat"}`,
      );
      deleteButton.title = "Delete this chat";
      deleteButton.innerHTML = '<svg class="lucide" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 6 6 18" /> <path d="m6 6 12 12" /></svg>';
      deleteButton.addEventListener("click", (event) => {
        event.stopPropagation();
        deleteRecentChat(thread.thread_id, thread.title || "Untitled chat");
      });

      entry.append(item, renameButton, deleteButton);
      recentChatList.appendChild(entry);
    }
    recentChatsEmpty.hidden = threads.length > 0;
    recentChatsStatus.textContent = "";
    setActiveRecentChat();
  } catch (error) {
    recentChatsStatus.textContent = `Could not load recent chats: ${error.message}`;
    recentChatsEmpty.hidden = true;
  }
}

async function renameRecentChat(selectedThreadId, currentTitle) {
  const requestedTitle = window.prompt("Rename chat", currentTitle);
  if (requestedTitle === null) {
    return;
  }
  const title = requestedTitle.trim();
  if (!title) {
    recentChatsStatus.textContent = "A chat title cannot be empty.";
    return;
  }

  try {
    const response = await fetch(
      `/chat/threads/${encodeURIComponent(selectedThreadId)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title }),
      },
    );
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not rename this chat."));
    }
    recentChatsStatus.textContent = `Chat renamed to ${payload.title}.`;
    await loadRecentChats();
  } catch (error) {
    recentChatsStatus.textContent = `Could not rename chat: ${error.message}`;
  }
}

function setComposerLocked(locked) {
  input.disabled = locked;
  sendButton.disabled = locked;
  uploadDataButton.disabled = locked;
}

function resetChatState() {
  pendingQuestion = "";
  clarificationAttempts = 0;
  recentContext = [];
  pendingWriteQuestion = "";
  approvalPending = false;
  activeTranscript = [];
  messages.replaceChildren();
  setComposerLocked(false);
}

async function openRecentChat(selectedThreadId) {
  if (isSending || isImporting) {
    return;
  }
  const loadId = ++chatLoadId;
  isLoadingChat = true;
  try {
    threadId = selectedThreadId;
    saveCurrentThread();
    resetChatState();

    let cachedChat = null;
    try {
      cachedChat = await readChatTranscript(selectedThreadId);
    } catch (error) {
      chatCacheStatus.textContent =
        `Local chat history could not be loaded: ${error.message}`;
    }
    let history = [];
    try {
      const response = await fetch(
        `/chat/history/${encodeURIComponent(selectedThreadId)}`,
      );
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(formatApiError(payload, "Could not load this chat."));
      }
      history = payload.history || [];
    } catch (error) {
      if (!cachedChat) {
        throw error;
      }
    }
    if (loadId !== chatLoadId) {
      return;
    }

    const entries = cachedChat && Array.isArray(cachedChat.entries)
      ? cachedChat.entries
      : [];
    if (cachedChat) {
      pendingQuestion = cachedChat.pendingQuestion || "";
      clarificationAttempts = Number.isInteger(cachedChat.clarificationAttempts)
        ? cachedChat.clarificationAttempts
        : 0;
    }
    const savedQuestions = entries.filter((entry) => entry.role === "user").length;
    for (const turn of history.slice(savedQuestions)) {
      const saved = turn.result;
      entries.push(
        { role: "user", text: turn.question },
        {
          role: "assistant",
          text: saved?.answer || saved?.response || turn.memory_response
            || "No saved result for this question. Ask it again to see it.",
          ...(saved ? { result: saved } : {}),
        },
      );
    }

    activeTranscript = entries;
    for (const entry of entries) {
      const content = addMessage(entry.role, entry.text, false);
      if (entry.result) {
        addResultCard(content, entry.result, false);
      }
      if (entry.template) {
        addClarificationTemplate(content, false);
      }
      if (entry.approval) {
        approvalPending = true;
        pendingWriteQuestion = entry.approval.question || "";
        addApprovalCard(content, entry.approval.pending, selectedThreadId);
      }
      if (entry.role === "user") {
        rememberContext(entry.text);
      }
    }
    setComposerLocked(approvalPending);
    welcome.hidden = messages.childElementCount > 0;
    status.textContent = approvalPending
      ? "Review the operation and confirm or cancel it."
      : messages.childElementCount ? "" : "This chat has no saved messages.";
    setActiveRecentChat();
    scrollToLatest();
  } catch (error) {
    recentChatsStatus.textContent = `Could not open this chat: ${error.message}`;
    status.textContent = recentChatsStatus.textContent;
  } finally {
    if (loadId === chatLoadId) {
      isLoadingChat = false;
    }
  }
}

function rememberApproval(pending, question) {
  const lastEntry = activeTranscript[activeTranscript.length - 1];
  if (lastEntry && lastEntry.role === "assistant") {
    lastEntry.approval = { pending, question };
    scheduleChatSave();
  }
}

function forgetApprovals() {
  for (const entry of activeTranscript) {
    delete entry.approval;
  }
  scheduleChatSave();
}

function rememberContext(entry) {
  recentContext.push(entry);
  recentContext = recentContext.slice(-8);
}

function scrollToLatest() {
  conversation.scrollTop = conversation.scrollHeight;
}

const FETCH_STEPS = [
  "Connecting to database…",
  "Reading tables…",
  "Fetching your data…",
  "Preparing the answer…",
];
let fetchTimer = null;

function setTypingIndicator(visible) {
  typingIndicator.hidden = !visible;
  if (visible) requestAnimationFrame(scrollToLatest);
  const label = document.getElementById("fetch-text");
  if (!visible) {
    clearInterval(fetchTimer);
    fetchTimer = null;
  } else if (!fetchTimer && label) {
    let step = 0;
    label.textContent = FETCH_STEPS[0];
    fetchTimer = setInterval(() => {
      step = Math.min(step + 1, FETCH_STEPS.length - 1);
      label.textContent = FETCH_STEPS[step];
    }, 1400);
  }
}

function addMessage(role, text, record = true) {
  if (welcome) {
    welcome.hidden = true;
  }
  const article = document.createElement("article");
  article.className = `message ${role}`;

  const content = document.createElement("div");
  content.className = "message-content";

  const label = document.createElement("p");
  label.className = "message-label";
  label.textContent = role === "assistant" ? "DataMind" : "You";

  const paragraph = document.createElement("p");
  paragraph.className = "message-text";
  paragraph.textContent = text;

  content.append(label, paragraph);
  if (role === "user") {
    const editButton = document.createElement("button");
    editButton.type = "button";
    editButton.className = "edit-prompt-button";
    editButton.textContent = "Edit";
    editButton.setAttribute("aria-label", "Edit this prompt");
    editButton.addEventListener("click", () => {
      editPrompt(article, paragraph, editButton);
    });
    content.appendChild(editButton);
  }
  const avatar = document.createElement("span");
  avatar.className = "avatar";
  avatar.setAttribute("aria-hidden", "true");
  avatar.textContent = role === "assistant" ? "D" : "U";

  article.append(avatar, content);
  messages.appendChild(article);
  if (record) {
    activeTranscript.push({ role, text });
    scheduleChatSave();
  }
  scrollToLatest();

  return content;
}

function editPrompt(article, paragraph, editButton) {
  if (isSending || isImporting || approvalPending || isEditingPrompt) {
    return;
  }
  isEditingPrompt = true;

  const editForm = document.createElement("form");
  editForm.className = "edit-prompt-form";

  const editor = document.createElement("textarea");
  editor.maxLength = 1000;
  editor.rows = Math.min(6, Math.max(2, paragraph.textContent.split("\n").length));
  editor.value = paragraph.textContent;

  const actions = document.createElement("div");
  actions.className = "edit-prompt-actions";
  const cancelButton = document.createElement("button");
  cancelButton.type = "button";
  cancelButton.className = "edit-prompt-cancel";
  cancelButton.textContent = "Cancel";
  const updateButton = document.createElement("button");
  updateButton.type = "submit";
  updateButton.className = "edit-prompt-submit";
  updateButton.textContent = "Update";
  actions.append(cancelButton, updateButton);
  editForm.append(editor, actions);

  paragraph.hidden = true;
  editButton.hidden = true;
  article.querySelector(".message-content").appendChild(editForm);
  editor.focus();
  editor.setSelectionRange(editor.value.length, editor.value.length);

  cancelButton.addEventListener("click", () => {
    editForm.remove();
    paragraph.hidden = false;
    editButton.hidden = false;
    isEditingPrompt = false;
  });

  editForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const updatedPrompt = editor.value.trim();
    if (!updatedPrompt || isSending) {
      return;
    }

    updateButton.disabled = true;
    cancelButton.disabled = true;
    status.textContent = "Updating prompt...";
    const turnNumber =
      Array.from(messages.querySelectorAll(".message.user")).indexOf(article) + 1;

    try {
      const response = await fetch(
        `/chat/memory/${encodeURIComponent(threadId)}/from/${turnNumber}`,
        { method: "DELETE" },
      );
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(formatApiError(payload, "Could not update this prompt."));
      }

      const transcriptIndex = Array.from(messages.children).indexOf(article);
      activeTranscript = activeTranscript.slice(0, transcriptIndex);
      while (messages.children[transcriptIndex]) {
        messages.children[transcriptIndex].remove();
      }
      recentContext = [];
      for (const entry of activeTranscript.filter((item) => item.role === "user")) {
        rememberContext(entry.text);
      }
      pendingQuestion = "";
      clarificationAttempts = 0;
      pendingWriteQuestion = "";
      input.value = "";
      input.style.height = "auto";
      await sendMessage(updatedPrompt);
      isEditingPrompt = false;
    } catch (error) {
      updateButton.disabled = false;
      cancelButton.disabled = false;
      isEditingPrompt = false;
      status.textContent = `Could not update prompt: ${error.message}`;
    }
  });
}

function addClarificationTemplate(content, record = true) {
  const section = document.createElement("section");
  section.className = "clarification-template";

  const heading = document.createElement("h3");
  heading.textContent = "Let's make the question clearer";

  const explanation = document.createElement("p");
  explanation.textContent =
    "I still need more detail after your last refinement. Fill in what you know; leave optional fields blank.";

  const form = document.createElement("form");
  form.className = "clarification-form";

  function addTextField(labelText, placeholder, maxLength, required = false) {
    const label = document.createElement("label");
    label.textContent = labelText;
    const field = document.createElement("textarea");
    field.rows = 2;
    field.maxLength = maxLength;
    field.placeholder = placeholder;
    field.required = required;
    form.append(label, field);
    return field;
  }

  const goalField = addTextField(
    "What do you want to find or understand?",
    "e.g. total revenue, top customers, or low stock",
    400,
    true,
  );
  const dataField = addTextField(
    "Which table, field, or subject should I use?",
    "e.g. orders and order date; leave blank if unsure",
    300,
  );
  const filterField = addTextField(
    "Any filters or time period?",
    "e.g. only completed orders from this year",
    300,
  );

  const outputLabel = document.createElement("label");
  outputLabel.textContent = "How should I present the result?";
  const outputField = document.createElement("select");
  for (const [value, labelText] of [
    ["concise", "Concise answer"],
    ["table", "Table of results"],
    ["summary", "Summary or calculation"],
    ["chart", "Chart, if the data supports one"],
  ]) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = labelText;
    outputField.appendChild(option);
  }
  form.append(outputLabel, outputField);

  const submit = document.createElement("button");
  submit.type = "submit";
  submit.className = "clarification-submit";
  submit.textContent = "Send clarified question";
  form.appendChild(submit);

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (isSending || !form.reportValidity()) {
      return;
    }
    const details = [
      `Goal: ${goalField.value.trim()}`,
      dataField.value.trim()
        ? `Data or fields: ${dataField.value.trim()}`
        : "",
      filterField.value.trim()
        ? `Filters or time period: ${filterField.value.trim()}`
        : "",
      `Preferred output: ${outputField.options[outputField.selectedIndex].text}`,
    ].filter(Boolean);
    submit.disabled = true;
    sendMessage(details.join("\n"));
  });

  section.append(heading, explanation, form);
  content.appendChild(section);

  if (record) {
    const lastEntry = activeTranscript[activeTranscript.length - 1];
    if (lastEntry && lastEntry.role === "assistant") {
      lastEntry.template = true;
      scheduleChatSave();
    }
  }
}

function formatMetric(value, label) {
  if (typeof value !== "number") {
    return String(value);
  }

  const formatted = new Intl.NumberFormat(undefined, {
    maximumFractionDigits: 2,
  }).format(value);
  return label.includes("margin") ? `${formatted}%` : formatted;
}

function buildResultTable(columns, rows) {
  const wrap = document.createElement("div");
  wrap.className = "result-table-wrap";
  const table = document.createElement("table");
  table.className = "result-table";
  const head = table.createTHead().insertRow();
  for (const column of columns) {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = column;
    head.appendChild(th);
  }
  const body = table.createTBody();
  const CHUNK = 1000;
  let rendered = 0;
  const outer = document.createElement("div");

  const moreButton = document.createElement("button");
  moreButton.type = "button";
  moreButton.className = "show-more-rows";
  const allButton = document.createElement("button");
  allButton.type = "button";
  allButton.className = "show-more-rows show-all-rows";
  allButton.textContent = `Show all ${rows.length.toLocaleString()} rows`;

  function renderChunk(showAll = false) {
    const end = showAll ? rows.length : Math.min(rendered + CHUNK, rows.length);
    for (; rendered < end; rendered += 1) {
      const row = rows[rendered];
      const tr = body.insertRow();
      for (const column of columns) {
        tr.insertCell().textContent = row[column] == null ? "" : String(row[column]);
      }
    }
    if (rendered >= rows.length) {
      moreButton.hidden = true;
      allButton.hidden = true;
    } else {
      moreButton.textContent =
        `Showing ${rendered.toLocaleString()} of ${rows.length.toLocaleString()} rows. ` +
        `Show next ${Math.min(CHUNK, rows.length - rendered).toLocaleString()}`;
      allButton.hidden = false;
    }
  }

  moreButton.addEventListener("click", () => renderChunk(false));
  allButton.addEventListener("click", () => renderChunk(true));
  renderChunk(false);
  wrap.appendChild(table);
  outer.append(wrap, moreButton, allButton);
  return outer;
}

function addResultCard(content, payload, record = true) {
  const card = document.createElement("section");
  card.className = "result-card";

  const metricEntries = Object.entries(payload.metrics || {})
    .filter(([label]) => label !== "rows_analyzed");
  if (metricEntries.length) {
    const summaryHeading = document.createElement("h3");
    summaryHeading.textContent = "Summary";
    card.appendChild(summaryHeading);

    const summary = document.createElement("p");
    summary.className = "analytics-message";
    summary.textContent = payload.analytics_message || "Query completed.";
    card.appendChild(summary);

    const grid = document.createElement("div");
    grid.className = "metric-grid";
    for (const [label, value] of metricEntries) {
      const metric = document.createElement("article");
      metric.className = "metric-card";

      const metricLabel = document.createElement("p");
      metricLabel.className = "metric-label";
      metricLabel.textContent = label.replace(/_/g, " ");

      const metricValue = document.createElement("p");
      metricValue.className = "metric-value";
      metricValue.textContent = formatMetric(value, label);

      metric.append(metricLabel, metricValue);
      grid.appendChild(metric);
    }
    card.appendChild(grid);
  }

  const tablesData = Array.isArray(payload.tables_data)
    ? payload.tables_data
    : [];
  if (tablesData.length) {
    tablesData.forEach((tableEntry, index) => {
      const entryRows = Array.isArray(tableEntry.rows) ? tableEntry.rows : [];
      const entryCols = Array.isArray(tableEntry.columns) ? tableEntry.columns : [];
      const entryCount = Number.isFinite(tableEntry.row_count)
        ? tableEntry.row_count
        : entryRows.length;

      const section = document.createElement("details");
      section.className = "table-section";
      section.open = index === 0;

      const sectionSummary = document.createElement("summary");
      sectionSummary.textContent = tableEntry.truncated
        ? `${tableEntry.table} (first ${entryRows.length} of ${entryCount} rows)`
        : `${tableEntry.table} (${entryCount} ${entryCount === 1 ? "row" : "rows"})`;
      section.appendChild(sectionSummary);

      if (entryRows.length && entryCols.length) {
        section.appendChild(buildResultTable(entryCols, entryRows));
      } else {
        const empty = document.createElement("p");
        empty.className = "analytics-message";
        empty.textContent = "No rows in this table.";
        section.appendChild(empty);
      }
      card.appendChild(section);
    });
  } else if (payload.rows.length && payload.columns.length) {
    const resultsHeading = document.createElement("h3");
    resultsHeading.textContent = "Results";
    resultsHeading.style.marginTop = "20px";
    card.appendChild(resultsHeading);

    const count = document.createElement("p");
    count.className = "row-count";
    const returnedRows = Number.isFinite(payload.row_count)
      ? payload.row_count
      : payload.rows.length;
    const returnedLabel = returnedRows === 1 ? "row" : "rows";
    const shownLabel = payload.rows.length === 1 ? "row" : "rows";
    count.textContent = returnedRows === payload.rows.length
      ? `${returnedRows} ${returnedLabel} returned.`
      : `Showing ${payload.rows.length} ${shownLabel} of ` +
        `${returnedRows} ${returnedLabel} returned.`;
    card.appendChild(count);

    card.appendChild(buildResultTable(payload.columns, payload.rows));
  } else if (!payload.chart_url && !metricEntries.length && payload.sql) {
    const empty = document.createElement("p");
    empty.className = "analytics-message";
    empty.textContent = "No result rows were returned.";
    card.appendChild(empty);
  }

  if (payload.chart_url) {
    const chartHeading = document.createElement("h3");
    chartHeading.textContent = "Chart";
    chartHeading.style.marginTop = "20px";
    card.appendChild(chartHeading);

    const frame = document.createElement("iframe");
    frame.className = "chart-frame";
    frame.title = "Query results chart";
    frame.setAttribute("sandbox", "allow-scripts");
    frame.src = `${payload.chart_url}?t=${Date.now()}#${document.documentElement.dataset.theme}`;
    card.appendChild(frame);
  } else if (payload.chart_requested) {
    const chartNote = document.createElement("p");
    chartNote.className = "analytics-message";
    chartNote.textContent =
      "A chart needs at least two result rows and a numeric measure.";
    card.appendChild(chartNote);
  }

  if (payload.sql) {
    const details = document.createElement("details");
    details.className = "query-details";
    const summary = document.createElement("summary");
    summary.textContent = "View generated SQL";
    const query = document.createElement("pre");
    query.textContent = payload.sql;
    details.append(summary, query);
    card.appendChild(details);
  }

  content.appendChild(card);
  if (record) {
    const lastEntry = activeTranscript[activeTranscript.length - 1];
    if (lastEntry && lastEntry.role === "assistant") {
      lastEntry.result = payload;
      scheduleChatSave();
    }
  }
  addSavedAnalysis(content, payload);
  scrollToLatest();
}

function analysisNote(shared) {
  const held = shared.withheld?.length
    ? ` Held back: ${shared.withheld.join(", ")}.`
    : "";
  return `Shared with the AI: ${shared.rows_sampled} sample rows and totals over ` +
    `${shared.rows_summarised} rows.${held}`;
}

function showAnalysis(card, analysis) {
  card.className = "result-card";
  const heading = document.createElement("h3");
  heading.textContent = "AI analysis";
  const answer = document.createElement("p");
  answer.className = "analytics-message";
  answer.style.whiteSpace = "pre-wrap";
  answer.textContent = analysis.text;
  const note = document.createElement("p");
  note.className = "row-count";
  note.textContent = analysisNote(analysis.shared);
  card.replaceChildren(heading, answer, note);
}

function addSavedAnalysis(content, payload) {
  if (!payload.ai_analysis) return;
  const card = document.createElement("section");
  content.appendChild(card);
  showAnalysis(card, payload.ai_analysis);
}

function addApprovalCard(content, pendingApproval, pendingThreadId) {
  const card = document.createElement("section");
  card.className = "approval-card";

  const heading = document.createElement("h3");
  const approvalHeadings = {
    read: "Confirm data query",
    insert: "Confirm row insertion",
    update: "Confirm data update",
    delete: "Confirm record deletion",
    rename_column: "Confirm column rename",
    rename_table: "Confirm table rename",
    drop_table: "Confirm table deletion",
  };
  heading.textContent =
    approvalHeadings[pendingApproval.action] || "Review database operation";
  card.appendChild(heading);

  const description = document.createElement("p");
  if (pendingApproval.action === "read") {
    const tables = Array.isArray(pendingApproval.tables) && pendingApproval.tables.length
      ? pendingApproval.tables.join(", ")
      : "your connected database";
    const summaryText = pendingApproval.explanation
      ? ` ${pendingApproval.explanation}`
      : "";
    description.textContent =
      `Run a read-only SELECT query on ${tables}. ` +
      `No data will be modified.${summaryText}`;
  } else if (pendingApproval.action === "rename_column") {
    description.textContent =
      `Rename column "${pendingApproval.column}" to "${pendingApproval.new_column}" ` +
      `in ${pendingApproval.table}. Existing row values are preserved.`;
  } else if (pendingApproval.action === "rename_table") {
    description.textContent =
      `Rename table ${pendingApproval.table} to "${pendingApproval.new_table}". ` +
      "Rows are preserved. Saved queries or code using the old name will need updating.";
  } else if (pendingApproval.action === "drop_table") {
    description.textContent =
      `Are you sure you want to permanently drop ${pendingApproval.table} ` +
      "and all its data?";
  } else if (pendingApproval.action === "insert") {
    description.textContent = `Insert one row into ${pendingApproval.table}.`;
  } else {
    description.textContent =
      `${pendingApproval.action.toUpperCase()} on ${pendingApproval.table}. ` +
      `Estimated matching rows: ${pendingApproval.estimated_rows}. ` +
      "The count may change before confirmation.";
  }
  card.appendChild(description);

  if (pendingApproval.action === "drop_table") {
    const warning = document.createElement("p");
    warning.className = "approval-warning";
    warning.textContent =
      "This permanently removes the table structure and all its data. The " +
      "operation cannot be undone. " +
      (pendingApproval.cascade
        ? "Dependent objects (foreign keys, views) will also be removed."
        : "Dependent objects will not be cascaded.");
    card.appendChild(warning);
  } else if (pendingApproval.action === "delete") {
    const warning = document.createElement("p");
    warning.className = "approval-warning";
    warning.textContent =
      "This will permanently delete matching records if you approve.";
    card.appendChild(warning);
  }

  const details = document.createElement("details");
  if (pendingApproval.action === "read") {
    details.open = true;
  }
  const summary = document.createElement("summary");
  summary.textContent = pendingApproval.action === "read"
    ? "Exact SQL query"
    : "View exact operation";
  const statement = document.createElement("pre");
  statement.textContent = pendingApproval.sql;
  details.append(summary, statement);
  card.appendChild(details);

  const actions = document.createElement("div");
  actions.className = "approval-actions";
  const approve = document.createElement("button");
  approve.type = "button";
  approve.className = pendingApproval.action === "drop_table"
    ? "approve-operation delete-table-operation"
    : "approve-operation";
  approve.textContent = pendingApproval.action === "drop_table"
    ? "Delete table permanently"
    : pendingApproval.action === "delete"
      ? "Confirm delete"
      : pendingApproval.action === "insert"
        ? "Confirm insert"
        : pendingApproval.action === "rename_column" || pendingApproval.action === "rename_table"
          ? "Confirm rename"
          : pendingApproval.action === "read"
            ? "Run query"
            : "Confirm update";
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "cancel-operation";
  cancel.textContent = "Cancel";
  actions.append(approve, cancel);
  card.appendChild(actions);

  const result = document.createElement("p");
  result.className = "approval-result";
  result.setAttribute("role", "status");
  card.appendChild(result);

  approve.addEventListener("click", () => {
    resolvePendingOperation(
      pendingThreadId,
      true,
      result,
      actions,
      pendingApproval.action,
    );
  });
  cancel.addEventListener("click", () => {
    resolvePendingOperation(
      pendingThreadId,
      false,
      result,
      actions,
      pendingApproval.action,
    );
  });

  content.appendChild(card);
  scrollToLatest();
}

async function resolvePendingOperation(
  pendingThreadId,
  approved,
  result,
  actions,
  action = "write",
) {
  if (isSending || !approvalPending) {
    return;
  }

  const isRead = action === "read";
  isSending = true;
  input.disabled = true;
  sendButton.disabled = true;
  newChatButton.disabled = true;
  uploadDataButton.disabled = true;
  let expired = false;
  for (const button of actions.querySelectorAll("button")) {
    button.disabled = true;
  }
  status.textContent = approved
    ? (isRead ? "Running the approved query..." : "Applying the approved database change...")
    : (isRead ? "Cancelling the query..." : "Cancelling the database change...");
  setTypingIndicator(true);
  result.textContent = status.textContent;

  try {
    const response = await fetch("/approve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        thread_id: pendingThreadId,
        approved,
      }),
    });
    const payload = await readApiPayload(response);
    if (!response.ok) {
      expired = response.status === 409;
      throw new Error(formatApiError(payload, "Could not process this decision."));
    }
    forgetApprovals();

    if (payload.pending_approval) {
      approvalPending = true;
      result.textContent = "The previous query needed adjustment. Review the updated query below.";
      const retryContent = addMessage(
        "assistant",
        "Review the updated database operation before executing.",
      );
      addApprovalCard(retryContent, payload.pending_approval, pendingThreadId);
      rememberApproval(payload.pending_approval, pendingWriteQuestion);
      status.textContent = "Review the updated operation and confirm or cancel it.";
      return;
    }

    approvalPending = false;
    if (
      payload.answer
      || payload.rows?.length
      || payload.tables_data?.length
      || payload.chart_url
      || Object.keys(payload.metrics || {}).length
    ) {
      result.textContent = "Query approved and completed.";
      const answerContent = addMessage(
        "assistant",
        payload.answer || payload.response || "Here are the results:",
      );
      addResultCard(answerContent, payload);
    } else {
      result.textContent = "";
      addMessage("assistant", payload.response || "Decision completed.");
    }
    rememberContext(
      approved
        ? (isRead
          ? `Previous data query completed: ${pendingWriteQuestion}`
          : `Previous database change completed: ${pendingWriteQuestion}`)
        : (isRead
          ? `Previous data query was cancelled: ${pendingWriteQuestion}`
          : `Previous database change was cancelled: ${pendingWriteQuestion}`),
    );
    pendingWriteQuestion = "";
    if (!isRead && approved) {
      await loadDatabaseTables(true, "Updated after your change");
    }
    status.textContent = "You can ask a follow-up or start a new chat.";
    await loadRecentChats();
  } catch (error) {
    if (expired) {
      approvalPending = false;
      forgetApprovals();
      actions.hidden = true;
    } else {
      for (const button of actions.querySelectorAll("button")) {
        button.disabled = false;
      }
    }
    if (expired) {
      result.textContent = "This request has expired. Ask the question again.";
      status.textContent = "";
    } else {
      result.textContent =
        `Could not verify the operation result: ${error.message} ` +
        (isRead ? "Please try again." : "Check the database before retrying.");
      status.textContent = "Operation status needs verification.";
    }
  } finally {
    isSending = false;
    setTypingIndicator(false);
    input.disabled = approvalPending;
    sendButton.disabled = approvalPending;
    newChatButton.disabled = false;
    uploadDataButton.disabled = approvalPending;
    input.focus();
  }
}

function renderDatabaseTables(tables) {
  databaseTableList.replaceChildren();

  if (!tables.length) {
    tablesStatus.textContent = "No tables were found in the accessible schemas.";
    return;
  }

  tablesStatus.textContent = `${tables.length} tables found.`;
  for (const table of tables) {
    const card = document.createElement("section");
    card.className = "database-table-card";

    const headingRow = document.createElement("div");
    headingRow.style.cssText =
      "display:flex;align-items:center;justify-content:space-between;gap:12px;";
    const heading = document.createElement("h3");
    heading.textContent = table.name;
    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "cancel-operation";
    deleteButton.textContent = "Delete";
    deleteButton.title = `Delete table ${table.name}`;
    deleteButton.setAttribute("aria-label", `Delete table ${table.name}`);
    deleteButton.addEventListener("click", () => deleteDatabaseTable(table.name));
    headingRow.append(heading, deleteButton);
    card.appendChild(headingRow);

    const columns = document.createElement("ul");
    columns.className = "database-columns";
    for (const column of table.columns) {
      const item = document.createElement("li");
      const name = document.createElement("span");
      name.textContent = column.name;
      const type = document.createElement("code");
      type.textContent = column.type;
      item.append(name, type);
      columns.appendChild(item);
    }

    card.appendChild(columns);
    databaseTableList.appendChild(card);
  }
}

let tablesRequestId = 0;

async function deleteDatabaseTable(tableName, cascade = false, confirmed = false) {
  if (
    !confirmed
    && !window.confirm(
      `Permanently delete table "${tableName}" and all of its data?\n\nThis cannot be undone.`,
    )
  ) {
    return;
  }
  tablesRequestId += 1;
  tablesStatus.textContent = `Deleting ${tableName}...`;
  try {
    const response = await fetch("/tables/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tables: [tableName], cascade }),
    });
    const payload = await readApiPayload(response);
    if (!response.ok) {
      const detail = formatApiError(payload, "Could not delete the table.");
      if (!cascade && /depend/i.test(detail)) {
        if (window.confirm(
          `${detail}\n\nDelete it together with the objects that depend on it (CASCADE)?`,
        )) {
          return deleteDatabaseTable(tableName, true, true);
        }
      }
      throw new Error(detail);
    }
    renderDatabaseTables(payload.tables || []);
    tablesStatus.textContent +=
      ` Deleted ${tableName}. Schema updated at ${new Date().toLocaleTimeString()}.`;
    if (typeof rememberContext === "function") {
      rememberContext(`Table ${tableName} was deleted from the database.`);
    }
  } catch (error) {
    tablesStatus.textContent = `Could not delete ${tableName}: ${error.message}`;
  }
}


function showDatabaseTables(forceRefresh = false) {
  if (!databaseTablesDialog.open) {
    databaseTablesDialog.showModal();
  }
  return loadDatabaseTables(forceRefresh);
}

async function loadDatabaseTables(forceRefresh = false, reason = "") {
  const requestId = ++tablesRequestId;
  if (refreshTablesButton) {
    refreshTablesButton.disabled = true;
  }
  tablesStatus.textContent = forceRefresh ? "Checking the database..." : "Loading tables...";
  databaseTableList.replaceChildren();

  try {
    const params = new URLSearchParams();
    if (forceRefresh) {
      params.set("refresh", "true");
    }
    params.set("_ts", String(Date.now()));
    const response = await fetch(`/tables?${params.toString()}`, { cache: "no-store" });
    const payload = await readApiPayload(response);
    if (requestId !== tablesRequestId) {
      return;
    }
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not load database tables."));
    }
    renderDatabaseTables(payload.tables || []);
    const hidden = Number(payload.hidden_count || 0);
    if (hidden > 0) {
      tablesStatus.textContent +=
        ` ${hidden} table${hidden === 1 ? " is" : "s are"} hidden by the access policy` +
        " (DATAMIND_ALLOWED_TABLES / DATAMIND_DENIED_TABLES).";
    }
  } catch (error) {
    if (requestId === tablesRequestId) {
      tablesStatus.textContent = `Could not load database tables: ${error.message}`;
    }
  } finally {
    if (requestId === tablesRequestId && refreshTablesButton) {
      refreshTablesButton.disabled = false;
    }
  }
}

function clearImportPreview() {
  importApprovalToken = "";
  importPreview.hidden = true;
  confirmImportButton.disabled = true;
  importPreviewTable.replaceChildren();
}

function resetImportDialog() {
  fileImportForm.reset();
  importApprovalToken = "";
  importStatus.textContent = "";
  importPreview.hidden = true;
  importPreviewTable.replaceChildren();
  importSheetSelect.replaceChildren();
  importSheetSelect.hidden = true;
  importSheetLabel.hidden = true;
  confirmImportButton.disabled = true;
}

function suggestedTableName(fileName) {
  const baseName = fileName.replace(/\.[^.]+$/, "");
  let name = baseName
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!name || !/^[a-z]/.test(name)) {
    name = `imported_${name}`;
  }
  return name.slice(0, 63).replace(/_+$/g, "") || "imported_data";
}

const ALL_SHEETS_VALUE = "*";

function renderImportPreview(payload) {
  importApprovalToken = payload.approval_token;
  const allSheets = Boolean(payload.all_sheets);
  const sheetNames = payload.sheet_names || [];

  importSheetSelect.replaceChildren();
  if (sheetNames.length >= 2) {
    const allOption = document.createElement("option");
    allOption.value = ALL_SHEETS_VALUE;
    allOption.textContent = "All worksheets (each becomes its own table)";
    importSheetSelect.appendChild(allOption);
  }
  for (const sheetName of sheetNames) {
    const option = document.createElement("option");
    option.value = sheetName;
    option.textContent = sheetName;
    importSheetSelect.appendChild(option);
  }
  importSheetLabel.hidden = sheetNames.length < 2;
  importSheetSelect.hidden = sheetNames.length < 2;
  if (payload.selected_sheet) {
    importSheetSelect.value = payload.selected_sheet;
  }

  const table = document.createElement("table");
  table.className = "result-table";

  if (allSheets) {
    const tables = payload.tables || [];
    importPreviewTitle.textContent = `Review ${tables.length} new tables`;
    importPreviewCount.textContent =
      `${payload.row_count.toLocaleString()} rows across ${tables.length} ` +
      "worksheets will be imported, one table per worksheet." +
      ((payload.skipped || []).length
        ? ` Skipped (no data): ${payload.skipped.map((item) => item.sheet).join(", ")}.`
        : "");
    const head = table.createTHead().insertRow();
    for (const label of ["New table", "Worksheet", "Rows", "Columns"]) {
      const cell = document.createElement("th");
      cell.scope = "col";
      cell.textContent = label;
      head.appendChild(cell);
    }
    const body = table.createTBody();
    for (const entry of tables) {
      const row = body.insertRow();
      row.insertCell().textContent = `public.${entry.table_name}`;
      row.insertCell().textContent = entry.sheet;
      row.insertCell().textContent = entry.row_count.toLocaleString();
      row.insertCell().textContent =
        `${entry.columns.length}: ${entry.columns.join(", ")}`;
    }
  } else {
    importPreviewTitle.textContent = `Review public.${payload.table_name}`;
    importPreviewCount.textContent =
      `${payload.row_count.toLocaleString()} rows and ` +
      `${payload.columns.length} columns will be imported. ` +
      "Review the full preview below." +
      (sheetNames.length > 1
        ? ` This workbook has ${sheetNames.length} worksheets, but only ` +
          `"${payload.selected_sheet}" is imported. Choose "All worksheets" ` +
          "in the Worksheet list to import every sheet."
        : "");
    const head = table.createTHead().insertRow();
    for (const column of payload.columns) {
      const cell = document.createElement("th");
      cell.scope = "col";
      cell.textContent = `${column.name} (${column.type})`;
      head.appendChild(cell);
    }
    const body = table.createTBody();
    for (const row of payload.preview_rows || []) {
      const tableRow = body.insertRow();
      for (const column of payload.columns) {
        const cell = tableRow.insertCell();
        const value = row[column.name];
        cell.textContent = value == null ? "" : String(value);
      }
    }
  }

  importPreviewTable.replaceChildren(table);
  importPreview.hidden = false;
  confirmImportButton.disabled = false;
  importStatus.textContent =
    "Review the destination and sample rows. Nothing is written until you confirm.";
}

function setImportBusy(busy) {
  isImporting = busy;
  input.disabled = busy || isSending || approvalPending;
  sendButton.disabled = busy || isSending || approvalPending;
  newChatButton.disabled = busy || isSending;
  uploadDataButton.disabled = busy;
  previewImportButton.disabled = busy;
  confirmImportButton.disabled = busy || !importApprovalToken;
  setTypingIndicator(busy || isSending);
}

async function previewImport() {
  if (!fileImportForm.reportValidity()) {
    return;
  }
  const file = importFileInput.files[0];
  if (!file) {
    return;
  }

  clearImportPreview();
  setImportBusy(true);
  importStatus.textContent = "Reading file and preparing a preview...";

  try {
    const formData = new FormData();
    formData.append("file", file);
    formData.append("table_name", suggestedTableName(file.name));
    formData.append(
      "sheet_name",
      importSheetSelect.hidden ? "" : importSheetSelect.value,
    );
    const response = await fetch("/import/preview", {
      method: "POST",
      body: formData,
    });
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not preview this file."));
    }
    renderImportPreview(payload);
  } catch (error) {
    importStatus.textContent = `Could not preview the file: ${error.message}`;
  } finally {
    setImportBusy(false);
  }
}

async function confirmImport() {
  const file = importFileInput.files[0];
  if (!file || !importApprovalToken || isImporting) {
    return;
  }

  setImportBusy(true);
  importStatus.textContent = "Creating the table and importing the approved rows...";

  try {
    const formData = new FormData();
    formData.append("file", file);
    formData.append("table_name", suggestedTableName(file.name));
    formData.append(
      "sheet_name",
      importSheetSelect.hidden ? "" : importSheetSelect.value,
    );
    formData.append("approval_token", importApprovalToken);
    const response = await fetch("/import/approve", {
      method: "POST",
      body: formData,
    });
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not import this file."));
    }

    importApprovalToken = "";
    importStatus.textContent = payload.message;
    confirmImportButton.disabled = true;
    importPreviewCount.textContent =
      `Import complete: ${payload.row_count.toLocaleString()} rows added.`;
    if (databaseTablesDialog.open) {
      await showDatabaseTables(true);
    }
  } catch (error) {
    importStatus.textContent = `Import failed: ${error.message}`;
  } finally {
    setImportBusy(false);
  }
}

async function sendMessage(message) {
  const text = message.trim();
  if (!text || isSending || isLoadingChat) {
    return;
  }

  addMessage("user", text);
  const previousPendingQuestion = pendingQuestion;
  const previousClarificationAttempts = clarificationAttempts;
  let context = recentContext.slice(-3).join("\n").slice(-3000);
  rememberContext(text);
  const question = pendingQuestion
    ? `${pendingQuestion}\n\nUser clarification: ${text}`
    : text;
  pendingQuestion = "";

  isSending = true;
  input.disabled = true;
  sendButton.disabled = true;
  newChatButton.disabled = true;
  uploadDataButton.disabled = true;
  status.textContent = "Thinking...";
  setTypingIndicator(true);

  try {
    const ask = () => fetch("/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question,
        context,
        thread_id: threadId,
        skip_confirm: Boolean(skipConfirmToggle?.checked),
      }),
    });
    let response = await ask();
    if (response.status === 404) {
      // The saved chat belongs to another account: continue in a new one.
      threadId = crypto.randomUUID();
      context = "";
      saveCurrentThread();
      response = await ask();
    }
    const payload = await readApiPayload(response);
    if (!response.ok) {
      throw new Error(formatApiError(payload, "The request failed."));
    }

    threadId = payload.thread_id || threadId;
    saveCurrentThread();
    await loadRecentChats();
    disableClarificationTemplates();

    if (payload.pending_approval) {
      approvalPending = true;
      pendingQuestion = "";
      clarificationAttempts = 0;
      pendingWriteQuestion = question;
      const approvalMessage =
        payload.pending_approval.action === "read"
          ? "I've prepared a query for that. Take a look, and press Run query when you're happy with it. I won't fetch anything until then."
          : payload.pending_approval.action === "rename_table"
            ? "I can rename that table. Please check the details below. Nothing changes until you confirm."
          : payload.pending_approval.action === "rename_column"
            ? "I can rename that column. Please check the details below. Nothing changes until you confirm."
            : payload.pending_approval.action === "drop_table"
              ? "This will remove a whole table, so I want to be sure. The table and its data stay untouched until you confirm."
              : "I've prepared this change. Please review it below. Nothing in your database changes until you confirm.";
      const content = addMessage(
        "assistant",
        approvalMessage,
      );
      addApprovalCard(
        content,
        payload.pending_approval,
        threadId,
      );
      rememberApproval(payload.pending_approval, question);
      status.textContent =
        "Review the operation and confirm or cancel it.";
      return;
    }

    if (payload.response) {
      pendingQuestion = "";
      clarificationAttempts = 0;
      const content = addMessage("assistant", payload.response);
      if (
        (payload.rows?.length && payload.columns?.length)
        || payload.tables_data?.length
        || payload.chart_url
        || Object.keys(payload.metrics || {}).length
      ) {
        addResultCard(content, payload);
      } else {
        scheduleChatSave();
      }
      status.textContent = "Ask me a data question when you're ready.";
      return;
    }

    if (payload.clarification) {
      pendingQuestion = question;
      clarificationAttempts += 1;
      const content = addMessage("assistant", payload.clarification);
      if (clarificationAttempts >= 2) {
        addClarificationTemplate(content);
      }
      scheduleChatSave();
      status.textContent = "Reply to continue, or start a new chat.";
      return;
    }

    if (
      payload.answer
      || payload.rows?.length
      || payload.chart_url
      || Object.keys(payload.metrics || {}).length
    ) {
      pendingQuestion = "";
      clarificationAttempts = 0;
      const content = addMessage(
        "assistant",
        payload.answer || "Here are the results:",
      );
      addResultCard(content, payload);
      status.textContent = "You can ask a follow-up or start a new chat.";
    } else {
      addMessage(
        "assistant",
        "I couldn't complete that request. Please try again.",
      );
      status.textContent = "Please try again.";
    }
  } catch (error) {
    pendingQuestion = previousPendingQuestion;
    clarificationAttempts = previousClarificationAttempts;
    recentContext.pop();
    addMessage("assistant", `I couldn't complete that request: ${error.message}`);
    status.textContent = "Please try again.";
  } finally {
    isSending = false;
    setTypingIndicator(false);
    input.disabled = approvalPending;
    sendButton.disabled = approvalPending;
    newChatButton.disabled = false;
    uploadDataButton.disabled = approvalPending;
    input.focus();
  }
}

function disableClarificationTemplates() {
  for (const field of messages.querySelectorAll(
    ".clarification-form textarea, .clarification-form select, .clarification-form button",
  )) {
    field.disabled = true;
  }
}

// Welcome suggestions use the same send pipeline as a typed question.
const welcomeSuggestions = document.getElementById("welcome");
if (welcomeSuggestions) {
  welcomeSuggestions.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-question]");
    if (!chip || isSending || isLoadingChat) return;
    const question = chip.dataset.question;
    input.value = question;
    input.style.height = "auto";
    sendMessage(question);
  });
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const message = input.value;
  if (!message.trim() || isSending || isLoadingChat) {
    return;
  }
  input.value = "";
  input.style.height = "auto";
  sendMessage(message);
});

input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
});

input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    form.requestSubmit();
  }
});

function startNewChat() {
  chatLoadId += 1;
  isLoadingChat = false;
  threadId = crypto.randomUUID();
  saveCurrentThread();
  resetChatState();
  if (welcome) {
    welcome.hidden = false;
  }
  input.value = "";
  input.style.height = "auto";
  status.textContent = "New chat started.";
  setTypingIndicator(false);
  setActiveRecentChat();
  input.focus();
  scrollToLatest();
}

newChatButton.addEventListener("click", () => {
  if (isSending || isImporting) {
    return;
  }
  startNewChat();
});

async function deleteRecentChat(selectedThreadId, title) {
  if (isSending || isImporting || approvalPending) {
    return;
  }
  if (!window.confirm(
    `Delete "${title}" and its saved data from this device? This cannot be undone.`,
  )) {
    return;
  }

  const deletingCurrentChat = selectedThreadId === threadId;
  status.textContent = `Deleting "${title}"...`;
  try {
    const response = await fetch(
      `/chat/memory/${encodeURIComponent(selectedThreadId)}`,
      {
        method: "DELETE",
      },
    );
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not delete this chat."));
    }

    let cacheWarning = "";
    try {
      await deleteChatTranscript(selectedThreadId);
    } catch (error) {
      cacheWarning =
        ` The server chat was deleted, but local cached data could not be removed: ${error.message}`;
    }

    if (deletingCurrentChat) {
      startNewChat();
    }
    await loadRecentChats();
    status.textContent = `Chat "${title}" deleted.${cacheWarning}`;
  } catch (error) {
    status.textContent = `Could not delete chat: ${error.message}`;
  }
}

async function deleteAllChats() {
  if (isSending || isImporting || approvalPending) {
    return;
  }
  if (!window.confirm(
    "Delete all saved chats and their data from this device? This cannot be undone.",
  )) {
    return;
  }

  deleteAllChatsButton.disabled = true;
  status.textContent = "Deleting all chats...";
  try {
    const response = await fetch("/chat/threads", { method: "DELETE" });
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(formatApiError(payload, "Could not delete all chats."));
    }

    recentChatList.replaceChildren();
    recentChatsEmpty.hidden = false;
    recentChatsStatus.textContent = "";
    let cacheWarning = "";
    try {
      await clearChatTranscripts();
      chatCacheStatus.textContent = "";
    } catch (error) {
      cacheWarning =
        ` Server chats were deleted, but local cached data could not be removed: ${error.message}`;
    }

    startNewChat();
    await loadRecentChats();
    status.textContent = `All chats deleted.${cacheWarning}`;
  } catch (error) {
    status.textContent = `Could not delete all chats: ${error.message}`;
  } finally {
    deleteAllChatsButton.disabled = false;
  }
}

deleteAllChatsButton.addEventListener("click", deleteAllChats);

sidebarToggleButton.addEventListener("click", () => {
  const collapsed = sidebar.classList.toggle("collapsed");
  sidebarToggleButton.setAttribute("aria-expanded", String(!collapsed));
  sidebarToggleButton.setAttribute(
    "aria-label",
    collapsed ? "Expand sidebar" : "Collapse sidebar",
  );
  sidebarToggleButton.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
});

recentChatsToggleButton.addEventListener("click", () => {
  const expanded = recentChatsToggleButton.getAttribute("aria-expanded") !== "true";
  recentChatsToggleButton.setAttribute("aria-expanded", String(expanded));
  recentChatList.hidden = !expanded;
  recentChatsEmpty.hidden = !expanded || recentChatList.childElementCount > 0;
});

databaseTablesButton.addEventListener("click", () => showDatabaseTables(true));
if (refreshTablesButton) {
  refreshTablesButton.addEventListener("click", () => showDatabaseTables(true));
}
window.addEventListener("focus", () => {
  if (databaseTablesDialog.open) {
    loadDatabaseTables(true);
  }
});
closeTablesDialogButton.addEventListener("click", () => {
  databaseTablesDialog.close();
});
databaseTablesDialog.addEventListener("click", (event) => {
  if (event.target === databaseTablesDialog) {
    databaseTablesDialog.close();
  }
});

uploadDataButton.addEventListener("click", () => {
  resetImportDialog();
  fileImportDialog.showModal();
});
closeImportDialogButton.addEventListener("click", () => {
  if (!isImporting) {
    fileImportDialog.close();
  }
});
cancelImportButton.addEventListener("click", () => {
  if (!isImporting) {
    fileImportDialog.close();
  }
});
fileImportDialog.addEventListener("click", (event) => {
  if (event.target === fileImportDialog && !isImporting) {
    fileImportDialog.close();
  }
});
fileImportDialog.addEventListener("cancel", (event) => {
  if (isImporting) {
    event.preventDefault();
  }
});
fileImportForm.addEventListener("submit", (event) => {
  event.preventDefault();
  previewImport();
});
previewImportButton.addEventListener("click", previewImport);
confirmImportButton.addEventListener("click", confirmImport);
importFileInput.addEventListener("change", () => {
  clearImportPreview();
  importStatus.textContent = "";
});
importSheetSelect.addEventListener("change", () => {
  clearImportPreview();
  importStatus.textContent =
    "Worksheet changed. Preview the selected worksheet before confirming.";
});

saveCurrentThread();
loadRecentChats().then(() => {
  if (recentChatList.querySelector(`[data-thread-id="${threadId}"]`)) {
    openRecentChat(threadId);
  }
});

/* The concise accuracy disclaimer is static in index.html. */
