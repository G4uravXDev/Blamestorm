/**
 * Blamestorm — AI-powered Git & GitHub Manager (Django Edition)
 * Global JavaScript helper, CSRF support, & keyboard shortcuts
 */

function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  if (meta && meta.content && meta.content !== "NOTPROVIDED") {
    return meta.content;
  }
  const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : "";
}

document.addEventListener("DOMContentLoaded", function () {
  // Initialize collapsible sidebar state
  initSidebar();

  // ── Smooth Button Click Feedback & Ripple Effect ────────────────
  document.addEventListener("pointerdown", function (e) {
    const btn = e.target.closest("button, .btn, input[type='button'], input[type='submit'], .sidebar-toggle-btn");
    if (!btn || btn.disabled) return;

    const rect = btn.getBoundingClientRect();
    const ripple = document.createElement("span");
    ripple.className = "btn-ripple";

    const size = Math.max(rect.width, rect.height) * 2;
    const x = e.clientX - rect.left - size / 2;
    const y = e.clientY - rect.top - size / 2;

    ripple.style.width = `${size}px`;
    ripple.style.height = `${size}px`;
    ripple.style.left = `${x}px`;
    ripple.style.top = `${y}px`;

    btn.appendChild(ripple);

    setTimeout(() => {
      ripple.remove();
    }, 500);
  });

  // ── Keyboard Shortcuts ──────────────────────────────────────────
  document.addEventListener("keydown", function (e) {
    // Ignore keystrokes when focused on input, textarea, or contentEditable
    const activeTag = document.activeElement ? document.activeElement.tagName.toLowerCase() : "";
    if (activeTag === "input" || activeTag === "textarea" || activeTag === "select") {
      if (e.key === "Escape") {
        document.activeElement.blur();
      }
      return;
    }

    if (e.ctrlKey || e.altKey || e.metaKey) return;

    switch (e.key) {
      case "s":
        window.location.href = "/staging/";
        break;
      case "c":
        window.location.href = "/commit/";
        break;
      case "b":
        window.location.href = "/branches/";
        break;
      case "l":
        window.location.href = "/timeline/";
        break;
      case "t":
        window.location.href = "/time-travel/";
        break;
      case "r":
        window.location.href = "/reflog/";
        break;
      case "x":
        window.location.href = "/stash/";
        break;
      case "m":
        window.location.href = "/merge/";
        break;
      case "B":
        window.location.href = "/bisect/";
        break;
      case "p":
        window.location.href = "/cherry-pick/";
        break;
      case "w":
        window.location.href = "/workflow/";
        break;
      case "g":
        window.location.href = "/github/";
        break;
      case "A":
        window.location.href = "/agent/";
        break;
      case "?":
        openModal("shortcutsModal");
        break;
      case "Escape":
        closeAllModals();
        break;
    }
  });
});

// ── Collapsible Sidebar Helpers ──────────────────────────────────
function updateSidebarUI(isExpanded) {
  const sidebar = document.getElementById("zitSidebar");
  if (!sidebar) return;
  const toggleIcon = document.getElementById("sidebarToggleIcon");

  if (isExpanded) {
    sidebar.classList.add("expanded");
    document.body.classList.add("sidebar-expanded");
    if (toggleIcon) toggleIcon.textContent = "❮";
  } else {
    sidebar.classList.remove("expanded");
    document.body.classList.remove("sidebar-expanded");
    if (toggleIcon) toggleIcon.textContent = "❯";
  }
}

function toggleSidebar() {
  const sidebar = document.getElementById("zitSidebar");
  if (!sidebar) return;
  const isExpandedNow = sidebar.classList.contains("expanded");
  const nextExpanded = !isExpandedNow;
  updateSidebarUI(nextExpanded);
  try {
    localStorage.setItem("blamestorm_sidebar_expanded", nextExpanded ? "true" : "false");
  } catch (e) {}
}

function initSidebar() {
  const sidebar = document.getElementById("zitSidebar");
  if (!sidebar) return;
  let isExpanded = false;
  try {
    const val = localStorage.getItem("blamestorm_sidebar_expanded");
    if (val === "true") isExpanded = true;
  } catch (e) {}
  updateSidebarUI(isExpanded);
}

// ── Modal Helpers ────────────────────────────────────────────────
function openModal(modalId) {
  const modal = document.getElementById(modalId);
  if (modal) modal.classList.add("active");
}

function closeModal(modalId) {
  const modal = document.getElementById(modalId);
  if (modal) modal.classList.remove("active");
}

function closeAllModals() {
  document.querySelectorAll(".modal-overlay").forEach(function (m) {
    m.classList.remove("active");
  });
}

// ── Generic Git Command AJAX Caller ─────────────────────────────
async function runGitAction(action, payload = {}, reloadOnSuccess = true) {
  try {
    const res = await fetch("/api/git-command/", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": getCsrfToken()
      },
      body: JSON.stringify({ action: action, ...payload })
    });
    const data = await res.json();
    if (data.success) {
      if (reloadOnSuccess) {
        window.location.reload();
      } else {
        showToast("Git action completed successfully", "success");
        return data;
      }
    } else {
      showToast(data.stderr || data.error || "Git command failed", "danger");
      return data;
    }
  } catch (err) {
    showToast("Network / server error: " + err, "danger");
  }
}

// ── Toast Notification System ────────────────────────────────────
function showToast(message, type = "info") {
  let toastContainer = document.getElementById("zit-toast-container");
  if (!toastContainer) {
    toastContainer = document.createElement("div");
    toastContainer.id = "zit-toast-container";
    toastContainer.style.position = "fixed";
    toastContainer.style.bottom = "20px";
    toastContainer.style.right = "20px";
    toastContainer.style.zIndex = "9999";
    toastContainer.style.display = "flex";
    toastContainer.style.flexDirection = "column";
    toastContainer.style.gap = "8px";
    document.body.appendChild(toastContainer);
  }

  const toast = document.createElement("div");
  toast.className = `alert alert-${type}`;
  toast.style.minWidth = "260px";
  toast.style.maxWidth = "420px";
  toast.style.boxShadow = "0 8px 16px rgba(0,0,0,0.5)";
  toast.style.margin = "0";
  const span = document.createElement("span");
  span.textContent = String(message);
  toast.appendChild(span);

  toastContainer.appendChild(toast);
  setTimeout(() => {
    toast.remove();
  }, 4000);
}

// ── Repository Switcher ──────────────────────────────────────────
async function switchRepository(path) {
  try {
    const res = await fetch("/api/switch-repo/", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": getCsrfToken()
      },
      body: JSON.stringify({ path: path })
    });
    const data = await res.json();
    if (data.success) {
      window.location.reload();
    } else {
      showToast(data.error || "Failed to switch repository", "danger");
    }
  } catch (err) {
    showToast("Error switching repo: " + err, "danger");
  }
}
