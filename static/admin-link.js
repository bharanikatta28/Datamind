fetch("/admin/users", { cache: "no-store" }).then((response) => {
  if (response.ok) {
    document.getElementById("users-link").hidden = false;
  }
}).catch(() => {});

const signOut = document.createElement("a");
signOut.href = "/logout";
signOut.className = "sidebar-button sign-out";
signOut.title = "Sign out";
signOut.setAttribute("aria-label", "Sign out");
signOut.innerHTML = '<span class="sidebar-icon" aria-hidden="true"><svg class="lucide" viewBox="0 0 24 24" aria-hidden="true"><path d="m16 17 5-5-5-5" /> <path d="M21 12H9" /> <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" /></svg></span><span class="sidebar-label">Sign out</span>';
signOut.addEventListener("click", async (event) => {
  event.preventDefault();
  signOut.setAttribute("aria-disabled", "true");
  signOut.classList.add("disabled");
  try {
    if (typeof window.datamindClearLocalChatData === "function") {
      await window.datamindClearLocalChatData();
    }
  } catch (error) {
    // Continue to server sign-out even if local cache deletion fails.
  } finally {
    window.location.assign("/logout");
  }
});
document.getElementById("sidebar").appendChild(signOut);
