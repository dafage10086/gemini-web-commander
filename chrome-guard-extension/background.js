// Gemini MCP KeepAlive & Block Guard - MV3 Background Service Worker
function lockGeminiTabActive(tabId) {
  if (typeof tabId !== "number") return;
  try {
    chrome.tabs.update(tabId, { autoDiscardable: false }, () => {
      void chrome.runtime.lastError;
    });
  } catch (_) {}
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  const url = (changeInfo && changeInfo.url) || (tab && tab.url) || "";
  if (url.includes("gemini.google.com")) {
    lockGeminiTabActive(tabId);
  }
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.tabs.query({ url: "*://gemini.google.com/*" }, (tabs) => {
    for (const t of tabs || []) {
      if (t && typeof t.id === "number") lockGeminiTabActive(t.id);
    }
  });
});

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "gemini-mcp-keepalive") return;
  if (port.sender && port.sender.tab && typeof port.sender.tab.id === "number") {
    lockGeminiTabActive(port.sender.tab.id);
  }
  port.onMessage.addListener((msg) => {
    if (msg && msg.type === "PING") {
      if (port.sender && port.sender.tab && typeof port.sender.tab.id === "number") {
        lockGeminiTabActive(port.sender.tab.id);
      }
      try {
        port.postMessage({ type: "PONG", ts: Date.now() });
      } catch (_) {}
    }
  });
});
