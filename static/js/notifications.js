/* Real-time Notification Center & Navbar Bell client.
 * Security:
 * - Renders ALL notification text strictly via textContent (never innerHTML).
 * - Reuses a single shared Socket.IO connection on window.marketplaceSocket.
 * - Never stores notification contents in localStorage/sessionStorage.
 */
(function () {
  "use strict";

  const bellBtn = document.getElementById("notifBellBtn");
  const dropdown = document.getElementById("notifDropdown");
  const dropdownList = document.getElementById("notifDropdownList");
  const badgeEls = document.querySelectorAll("[data-notif-badge]");
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";

  if (!bellBtn && !document.getElementById("notifCenterList")) return;

  function updateBadges(count) {
    const n = Math.max(0, parseInt(count, 10) || 0);
    badgeEls.forEach((el) => {
      el.textContent = n > 99 ? "99+" : String(n);
      el.style.display = n > 0 ? "inline-flex" : "none";
    });
  }

  function renderDropdownItem(notif) {
    const item = document.createElement("a");
    item.href = notif.link && notif.link.startsWith("/") && !notif.link.startsWith("//")
      ? notif.link
      : "/notifications";
    item.className = "notif-drop-item" + (notif.is_read ? "" : " unread");

    const title = document.createElement("strong");
    title.textContent = notif.title || "Notification";

    const body = document.createElement("p");
    body.textContent = notif.body || "";

    const time = document.createElement("span");
    time.textContent = notif.time_ago || "Just now";

    item.appendChild(title);
    item.appendChild(body);
    item.appendChild(time);
    return item;
  }

  async function loadDropdownPreview() {
    if (!dropdownList) return;
    dropdownList.textContent = "";
    const loading = document.createElement("div");
    loading.className = "notif-drop-empty";
    loading.textContent = "Loading…";
    dropdownList.appendChild(loading);

    try {
      const resp = await fetch("/notifications/api?per_page=5", {
        headers: { Accept: "application/json" },
      });
      if (!resp.ok) throw new Error("Failed");
      const data = await resp.json();
      updateBadges(data.unread_count);
      dropdownList.textContent = "";
      const items = data.notifications || [];
      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "notif-drop-empty";
        empty.textContent = "No notifications yet.";
        dropdownList.appendChild(empty);
        return;
      }
      items.forEach((n) => dropdownList.appendChild(renderDropdownItem(n)));
    } catch (e) {
      dropdownList.textContent = "";
      const err = document.createElement("div");
      err.className = "notif-drop-empty";
      err.textContent = "Could not load notifications.";
      dropdownList.appendChild(err);
    }
  }

  if (bellBtn && dropdown) {
    bellBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      const isOpen = dropdown.classList.toggle("open");
      bellBtn.setAttribute("aria-expanded", String(isOpen));
      if (isOpen) loadDropdownPreview();
    });

    document.addEventListener("click", function (e) {
      if (!dropdown.contains(e.target) && !bellBtn.contains(e.target)) {
        dropdown.classList.remove("open");
        bellBtn.setAttribute("aria-expanded", "false");
      }
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        dropdown.classList.remove("open");
        bellBtn.setAttribute("aria-expanded", "false");
      }
    });
  }

  const markAllBtn = document.getElementById("notifDropMarkAll");
  if (markAllBtn) {
    markAllBtn.addEventListener("click", async function () {
      try {
        const resp = await fetch("/notifications/read-all", {
          method: "POST",
          headers: {
            "X-CSRFToken": csrfToken,
            Accept: "application/json",
          },
        });
        if (resp.ok) {
          updateBadges(0);
          loadDropdownPreview();
        }
      } catch (e) {
        /* ignore */
      }
    });
  }

  // Single shared Socket.IO client across pages
  if (typeof window.io === "function") {
    if (!window.marketplaceSocket) {
      window.marketplaceSocket = window.io({
        transports: ["websocket", "polling"],
        reconnection: true,
        reconnectionAttempts: 10,
        reconnectionDelay: 1500,
      });
    }
    const socket = window.marketplaceSocket;

    socket.on("notification_count_updated", (payload) => {
      if (payload && typeof payload.unread_count !== "undefined") {
        updateBadges(payload.unread_count);
      }
    });

    socket.on("new_notification", (notif) => {
      if (!notif) return;
      if (dropdown && dropdown.classList.contains("open") && dropdownList) {
        const empty = dropdownList.querySelector(".notif-drop-empty");
        if (empty) empty.remove();
        dropdownList.prepend(renderDropdownItem(notif));
      }
    });
  }
})();
