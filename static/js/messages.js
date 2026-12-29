/* Real-time buyer-seller chat client.
 * Security: renders ALL user-supplied text strictly via textContent (never innerHTML).
 */
(function () {
  "use strict";

  // Client-side inbox search filter
  const searchInput = document.getElementById("convSearchInput");
  if (searchInput) {
    searchInput.addEventListener("input", function () {
      const q = this.value.trim().toLowerCase();
      document.querySelectorAll(".chat-conv-item").forEach((item) => {
        const hay = item.getAttribute("data-search-text") || "";
        item.style.display = !q || hay.includes(q) ? "" : "none";
      });
    });
  }

  const container = document.getElementById("chatMessages");
  if (!container) return;

  const convId = container.getAttribute("data-conversation-id");
  const currentUserId = container.getAttribute("data-current-user-id");
  const csrfToken = container.getAttribute("data-csrf-token");
  let currentPage = parseInt(container.getAttribute("data-page") || "1", 10);

  const form = document.getElementById("chatSendForm");
  const input = document.getElementById("chatMessageInput");
  const sendBtn = document.getElementById("chatSendBtn");
  const errorBanner = document.getElementById("chatErrorBanner");
  const connDot = document.getElementById("connDot");
  const connText = document.getElementById("connText");
  const loadOlderBtn = document.getElementById("loadOlderBtn");

  function scrollToBottom() {
    container.scrollTop = container.scrollHeight;
  }

  function showError(msg) {
    if (!errorBanner) return;
    errorBanner.textContent = msg;
    errorBanner.style.display = "block";
    setTimeout(() => {
      if (errorBanner.textContent === msg) errorBanner.style.display = "none";
    }, 5000);
  }

  function setStatus(online, text) {
    if (connDot) {
      connDot.classList.toggle("online", online);
      connDot.classList.toggle("offline", !online);
    }
    if (connText) connText.textContent = text;
  }

  function buildMessageRow(msg) {
    const isMine = msg.sender_id === currentUserId;
    const row = document.createElement("div");
    row.className = "chat-bubble-row" + (isMine ? " mine" : "");
    row.setAttribute("data-msg-id", msg.id);

    const bubble = document.createElement("div");
    bubble.className = "chat-bubble";

    const sender = document.createElement("div");
    sender.className = "chat-bubble-sender";
    sender.textContent = msg.sender_name || "Community Member";

    const text = document.createElement("div");
    text.className = "chat-bubble-text";
    text.textContent = msg.message || "";

    const time = document.createElement("div");
    time.className = "chat-bubble-time";
    time.textContent = msg.created_display || "";

    if (isMine) {
      const readSpan = document.createElement("span");
      readSpan.className = "chat-read-flag";
      readSpan.setAttribute("data-read-for", msg.id);
      readSpan.textContent = msg.is_read ? " · Read" : "";
      time.appendChild(readSpan);
    }

    bubble.appendChild(sender);
    bubble.appendChild(text);
    bubble.appendChild(time);
    row.appendChild(bubble);
    return row;
  }

  function appendMessage(msg) {
    if (!msg || !msg.id) return;
    if (container.querySelector('[data-msg-id="' + msg.id + '"]')) return;
    const empty = document.getElementById("chatEmptyState");
    if (empty) empty.remove();
    container.appendChild(buildMessageRow(msg));
    scrollToBottom();

    // Update sidebar preview
    const preview = document.querySelector('[data-preview-for="' + msg.conversation_id + '"]');
    if (preview) preview.textContent = (msg.message || "").slice(0, 120);
  }

  scrollToBottom();

  // Load older history via JSON endpoint
  if (loadOlderBtn) {
    loadOlderBtn.addEventListener("click", async function () {
      loadOlderBtn.disabled = true;
      const prevHeight = container.scrollHeight;
      try {
        const nextPage = currentPage + 1;
        const resp = await fetch(
          "/messages/" + encodeURIComponent(convId) + "/history?page=" + nextPage,
          { headers: { Accept: "application/json" } }
        );
        if (!resp.ok) {
          showError("Could not load older messages.");
          return;
        }
        const data = await resp.json();
        const wrap = document.getElementById("loadOlderWrap");
        const frag = document.createDocumentFragment();
        (data.messages || []).forEach((m) => {
          if (!container.querySelector('[data-msg-id="' + m.id + '"]')) {
            frag.appendChild(buildMessageRow(m));
          }
        });
        if (wrap && wrap.nextSibling) {
          container.insertBefore(frag, wrap.nextSibling);
        } else {
          container.prepend(frag);
        }
        currentPage = data.page;
        container.scrollTop = container.scrollHeight - prevHeight;
        if (!data.has_older && wrap) wrap.remove();
      } catch (e) {
        showError("Network error while loading older messages.");
      } finally {
        loadOlderBtn.disabled = false;
      }
    });
  }

  // Socket.IO connection with graceful fallback
  let socket = null;
  let socketConnected = false;

  if (typeof window.io === "function") {
    socket = window.marketplaceSocket || window.io({
      transports: ["websocket", "polling"],
      reconnection: true,
      reconnectionAttempts: 10,
      reconnectionDelay: 1500,
    });
    window.marketplaceSocket = socket;

    if (socket.connected) {
      socketConnected = true;
      setStatus(true, "Connected");
      socket.emit("join_conversation", { conversation_id: convId });
    }

    socket.on("connect", () => {
      socketConnected = true;
      setStatus(true, "Connected");
      socket.emit("join_conversation", { conversation_id: convId });
    });

    socket.on("disconnect", () => {
      socketConnected = false;
      setStatus(false, "Reconnecting…");
    });

    socket.on("connect_error", () => {
      socketConnected = false;
      setStatus(false, "Offline — using standard send");
    });

    socket.on("receive_message", (msg) => {
      if (msg && msg.conversation_id === convId) {
        appendMessage(msg);
        if (msg.sender_id !== currentUserId) {
          socket.emit("mark_as_read", { conversation_id: convId });
        }
      }
    });

    socket.on("messages_read", (payload) => {
      if (payload && payload.reader_id !== currentUserId) {
        container.querySelectorAll(".chat-read-flag").forEach((el) => {
          el.textContent = " · Read";
        });
      }
    });

    socket.on("error_event", (payload) => {
      if (payload && payload.error) showError(payload.error);
    });

    window.addEventListener("beforeunload", () => {
      if (socket && socketConnected) {
        socket.emit("leave_conversation", { conversation_id: convId });
      }
    });
  } else {
    setStatus(false, "Standard messaging mode");
  }

  async function sendViaHttp(text) {
    const resp = await fetch(
      "/messages/" + encodeURIComponent(convId) + "/send",
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          Accept: "application/json",
        },
        body: JSON.stringify({ message: text }),
      }
    );
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showError(data.error || "Could not send message.");
      return;
    }
    if (data.message) appendMessage(data.message);
  }

  if (form && input) {
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        form.requestSubmit();
      }
    });

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      const text = input.value.trim();
      if (!text) return;
      if (text.length > 2000) {
        showError("Message must be 2,000 characters or fewer.");
        return;
      }

      if (sendBtn) sendBtn.disabled = true;
      try {
        if (socket && socketConnected) {
          socket.emit("send_message", {
            conversation_id: convId,
            message: text,
          });
        } else {
          await sendViaHttp(text);
        }
        input.value = "";
        input.focus();
      } finally {
        if (sendBtn) sendBtn.disabled = false;
      }
    });
  }
})();
