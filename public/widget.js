/**
 * Website Live Chat widget — embedded on a customer's own website via:
 *   <script src="https://your-deployment.example.com/widget.js" data-bot-id="BOT_ID" async></script>
 *
 * Deliberately dependency-free vanilla JS (no React/build step): the page embedding this is not
 * our app, so we can't assume any bundler or framework is present. Everything — markup, styles,
 * state — lives in this one file.
 *
 * Features:
 *  - AI Chat Widget: messages go through the same AI pipeline as every other channel
 *    (POST /api/v1/widget/:botId/messages -> ingestChannelMessage), so the bot's knowledge base,
 *    prompt, and confidence-based escalation all apply exactly as they do for WhatsApp/Telegram.
 *  - Human Agent Support: once a conversation escalates, an agent's replies arrive over the
 *    same Socket.IO "new_message" event the dashboard uses — no separate code path.
 *  - Real-time Chat: a Socket.IO connection joins this visitor's own conversation room so AI
 *    and agent replies (and typing indicators) appear live, not just on the next page load.
 *  - Conversation History: the visitor id + conversation id are cached in localStorage, so
 *    reopening the widget (or reloading the page) re-hydrates the prior transcript instead of
 *    starting over.
 */
(function () {
  "use strict";

  var scriptEl = document.currentScript;
  var botId = scriptEl && scriptEl.getAttribute("data-bot-id");
  if (!botId) {
    console.error("[LiveChat widget] missing data-bot-id on the <script> tag — widget not loaded.");
    return;
  }

  var API_BASE = (function () {
    try {
      return new URL(scriptEl.src).origin;
    } catch (e) {
      return "";
    }
  })();

  var STORAGE_KEY = "lc_widget_" + botId;

  function loadState() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    } catch (e) {
      return {};
    }
  }
  function saveState(patch) {
    var state = loadState();
    Object.assign(state, patch);
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (e) {
      /* storage disabled/full — the widget still works within this page load */
    }
    return state;
  }

  function uuid() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = (Math.random() * 16) | 0;
      var v = c === "x" ? r : (r & 0x3) | 0x8;
      return v.toString(16);
    });
  }

  var state = loadState();
  if (!state.visitorId) state = saveState({ visitorId: uuid() });

  // ---- DOM & styles -------------------------------------------------------

  var root = document.createElement("div");
  root.id = "lc-widget-root";
  document.addEventListener("DOMContentLoaded", mount);
  if (document.readyState === "complete" || document.readyState === "interactive") mount();

  var config = { primaryColor: "#4f46e5", orgName: "Support", greeting: "Hi! How can we help you today?" };
  var socket = null;
  var joinedConversationId = null;
  var mounted = false;

  function mount() {
    if (mounted) return;
    mounted = true;
    document.body.appendChild(root);
    injectStyles();
    render();
    fetchConfig();
  }

  function injectStyles() {
    var style = document.createElement("style");
    style.textContent =
      "#lc-widget-root{position:fixed;bottom:20px;right:20px;z-index:2147483000;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif}" +
      ".lc-bubble{width:56px;height:56px;border-radius:50%;background:var(--lc-color,#4f46e5);box-shadow:0 4px 16px rgba(0,0,0,.2);border:none;cursor:pointer;display:flex;align-items:center;justify-content:center;color:#fff}" +
      ".lc-bubble svg{width:26px;height:26px}" +
      ".lc-panel{position:fixed;bottom:88px;right:20px;width:340px;max-width:calc(100vw - 32px);height:480px;max-height:calc(100vh - 120px);background:#fff;border-radius:16px;box-shadow:0 12px 40px rgba(0,0,0,.25);display:flex;flex-direction:column;overflow:hidden}" +
      ".lc-header{background:var(--lc-color,#4f46e5);color:#fff;padding:14px 16px;display:flex;align-items:center;gap:10px}" +
      ".lc-header img{width:24px;height:24px;border-radius:6px;object-fit:contain;background:#fff}" +
      ".lc-header strong{font-size:14px}" +
      ".lc-header .lc-close{margin-left:auto;background:none;border:none;color:#fff;cursor:pointer;opacity:.85;font-size:18px;line-height:1}" +
      ".lc-messages{flex:1;overflow-y:auto;padding:12px;background:#f8fafc;display:flex;flex-direction:column;gap:8px}" +
      ".lc-msg{max-width:80%;padding:8px 12px;border-radius:14px;font-size:13px;line-height:1.4;white-space:pre-wrap;word-break:break-word}" +
      ".lc-msg.customer{align-self:flex-end;background:var(--lc-color,#4f46e5);color:#fff;border-bottom-right-radius:4px}" +
      ".lc-msg.other{align-self:flex-start;background:#fff;color:#1f2937;border:1px solid #e5e7eb;border-bottom-left-radius:4px}" +
      ".lc-msg.system{align-self:center;background:transparent;color:#9ca3af;font-size:11px;padding:2px}" +
      ".lc-typing{align-self:flex-start;color:#9ca3af;font-size:12px;padding:0 4px}" +
      ".lc-inputbar{display:flex;gap:8px;padding:10px;border-top:1px solid #e5e7eb;background:#fff}" +
      ".lc-inputbar input{flex:1;border:1px solid #d1d5db;border-radius:20px;padding:8px 14px;font-size:13px;outline:none}" +
      ".lc-inputbar button{background:var(--lc-color,#4f46e5);color:#fff;border:none;border-radius:20px;padding:8px 16px;font-size:13px;cursor:pointer}" +
      ".lc-inputbar button:disabled{opacity:.5;cursor:default}" +
      ".lc-powered{text-align:center;font-size:10px;color:#cbd5e1;padding:4px 0 8px}";
    document.head.appendChild(style);
  }

  var isOpen = false;
  var messages = []; // {id, sender: 'customer'|'ai'|'agent'|'system', content}
  var sending = false;

  function render() {
    root.innerHTML = "";
    root.style.setProperty("--lc-color", config.primaryColor);

    if (isOpen) {
      var panel = document.createElement("div");
      panel.className = "lc-panel";

      var header = document.createElement("div");
      header.className = "lc-header";
      if (config.logoUrl) {
        var img = document.createElement("img");
        img.src = config.logoUrl;
        header.appendChild(img);
      }
      var title = document.createElement("strong");
      title.textContent = config.orgName;
      header.appendChild(title);
      var closeBtn = document.createElement("button");
      closeBtn.className = "lc-close";
      closeBtn.innerHTML = "&times;";
      closeBtn.onclick = function () {
        isOpen = false;
        render();
      };
      header.appendChild(closeBtn);
      panel.appendChild(header);

      var messagesEl = document.createElement("div");
      messagesEl.className = "lc-messages";
      var displayMessages = messages.length ? messages : [{ id: "greeting", sender: "other", content: config.greeting }];
      displayMessages.forEach(function (m) {
        var bubble = document.createElement("div");
        bubble.className = "lc-msg " + (m.sender === "customer" ? "customer" : m.sender === "system" ? "system" : "other");
        bubble.textContent = m.content;
        messagesEl.appendChild(bubble);
      });
      panel.appendChild(messagesEl);

      var inputBar = document.createElement("div");
      inputBar.className = "lc-inputbar";
      var input = document.createElement("input");
      input.type = "text";
      input.placeholder = "Type a message…";
      input.disabled = sending;
      inputBar.appendChild(input);
      var sendBtn = document.createElement("button");
      sendBtn.textContent = "Send";
      sendBtn.disabled = sending;
      inputBar.appendChild(sendBtn);
      panel.appendChild(inputBar);

      var powered = document.createElement("div");
      powered.className = "lc-powered";
      powered.textContent = "Powered by Auto Resolution Platform";
      panel.appendChild(powered);

      function doSend() {
        var text = input.value.trim();
        if (!text || sending) return;
        input.value = "";
        sendMessage(text);
      }
      sendBtn.onclick = doSend;
      input.onkeydown = function (e) {
        if (e.key === "Enter") doSend();
      };

      root.appendChild(panel);
      messagesEl.scrollTop = messagesEl.scrollHeight;
      if (!sending) setTimeout(function () { input.focus(); }, 0);
    }

    var bubble = document.createElement("button");
    bubble.className = "lc-bubble";
    bubble.setAttribute("aria-label", isOpen ? "Close chat" : "Open chat");
    bubble.innerHTML = isOpen
      ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6 6 18M6 6l12 12"/></svg>'
      : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>';
    bubble.onclick = function () {
      isOpen = !isOpen;
      if (isOpen && !messages.length) loadHistory();
      if (isOpen) connectSocket();
      render();
    };
    root.appendChild(bubble);
  }

  function addMessage(msg) {
    messages.push(msg);
    render();
  }

  // ---- API calls ------------------------------------------------------------

  function fetchConfig() {
    fetch(API_BASE + "/api/v1/widget/" + encodeURIComponent(botId) + "/config")
      .then(function (r) {
        if (!r.ok) throw new Error("widget disabled");
        return r.json();
      })
      .then(function (res) {
        config = res.data;
        render();
      })
      .catch(function () {
        // Bot not found / widget disabled for this org — fail silently rather than showing a
        // broken bubble on someone's live website.
        root.style.display = "none";
      });
  }

  function loadHistory() {
    var s = loadState();
    if (!s.conversationId) return;
    fetch(
      API_BASE +
        "/api/v1/widget/" +
        encodeURIComponent(botId) +
        "/conversations/" +
        encodeURIComponent(s.conversationId) +
        "/messages?visitorId=" +
        encodeURIComponent(s.visitorId)
    )
      .then(function (r) {
        return r.json();
      })
      .then(function (res) {
        if (res.data && res.data.messages) {
          messages = res.data.messages.map(function (m) {
            return { id: m.id, sender: m.sender, content: m.content };
          });
          render();
        }
      })
      .catch(function () {});
  }

  function sendMessage(text) {
    var s = loadState();
    var localId = "local-" + Date.now();
    addMessage({ id: localId, sender: "customer", content: text });
    sending = true;
    render();

    fetch(API_BASE + "/api/v1/widget/" + encodeURIComponent(botId) + "/messages", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ visitorId: s.visitorId, content: text }),
    })
      .then(function (r) {
        return r.json();
      })
      .then(function (res) {
        sending = false;
        if (!res.success) {
          addMessage({ id: "err-" + Date.now(), sender: "system", content: res.message || "Something went wrong." });
          return;
        }
        if (res.data.conversationId && res.data.conversationId !== s.conversationId) {
          saveState({ conversationId: res.data.conversationId });
          connectSocket();
        }
        if (res.data.reply) {
          addMessage({ id: res.data.reply.id, sender: "ai", content: res.data.reply.content });
        } else {
          render();
        }
      })
      .catch(function () {
        sending = false;
        addMessage({ id: "err-" + Date.now(), sender: "system", content: "Couldn't send that — check your connection and try again." });
      });
  }

  // ---- Real-time (Socket.IO) -------------------------------------------------

  function connectSocket() {
    var s = loadState();
    if (!s.conversationId) return;
    if (joinedConversationId === s.conversationId && socket) return;

    function join() {
      socket.emit("join_conversation", s.conversationId);
      joinedConversationId = s.conversationId;
    }

    if (socket) {
      join();
      return;
    }

    loadSocketIoClient(function () {
      if (!window.io) return;
      socket = window.io(API_BASE, { transports: ["websocket", "polling"] });
      socket.on("connect", join);

      var seenIds = {};
      socket.on("new_message", function (message) {
        if (!message || message.conversationId !== loadState().conversationId) return;
        if (message.sender === "customer") return; // that's us — already rendered optimistically
        if (seenIds[message.id]) return;
        seenIds[message.id] = true;
        if (isOpen) {
          addMessage({ id: message.id, sender: message.sender, content: message.content });
        } else {
          messages.push({ id: message.id, sender: message.sender, content: message.content });
        }
      });

      socket.on("conversation_updated", function (conv) {
        if (conv && conv.status === "escalated" && isOpen) {
          addMessage({ id: "sys-" + Date.now(), sender: "system", content: "Connecting you with a team member…" });
        }
      });
    });
  }

  function loadSocketIoClient(cb) {
    if (window.io) return cb();
    var existing = document.getElementById("lc-socketio-script");
    if (existing) {
      existing.addEventListener("load", cb);
      return;
    }
    var s = document.createElement("script");
    s.id = "lc-socketio-script";
    s.src = API_BASE + "/socket.io/socket.io.js";
    s.onload = cb;
    document.head.appendChild(s);
  }
})();
