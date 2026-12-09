// Gemini MCP KeepAlive & Block Guard - Content Script
// 1. Keeps gemini.google.com 100% active in background tabs (WebLock + Silent WebAudio + Worker + MV3 Port)
// 2. Rescues MCP tool call blocks missed by MCP SuperAssistant when Gemini shows built-in Memory Recall / Thinking cards.
(() => {
  if (window.__geminiMcpGuardActive) return;
  window.__geminiMcpGuardActive = true;

  // ==================== 1. Always-Active Keep-Alive Engine ====================
  // Hold an indefinite Web Lock so Chromium PageScheduler exempts this tab from freezing
  if (navigator.locks && typeof navigator.locks.request === "function") {
    navigator.locks.request("gemini_mcp_keep_alive_lock", () => new Promise(() => {})).catch(() => {});
  }

  // Screen WakeLock when visible
  let wakeLock = null;
  async function acquireWakeLock() {
    if (!("wakeLock" in navigator) || document.visibilityState !== "visible") return;
    try {
      wakeLock = await navigator.wakeLock.request("screen");
    } catch (_) {}
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && !wakeLock) acquireWakeLock();
  });
  acquireWakeLock();

  // Ultra-silent WebAudio graph unlocked on first user gesture -> exempts background tab from 1-min timer throttling
  let audioUnlocked = false;
  function unlockSilentAudio() {
    if (audioUnlocked) return;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.frequency.value = 1;
      gain.gain.value = 0.00001; // -100 dB, completely inaudible
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      if (ctx.state === "suspended") ctx.resume().catch(() => {});
      audioUnlocked = true;
      window.__geminiMcpAudioCtx = ctx;
    } catch (_) {}
  }
  window.addEventListener("pointerdown", unlockSilentAudio, { once: true, passive: true });
  window.addEventListener("keydown", unlockSilentAudio, { once: true, passive: true });

  // Persistent MV3 background port heartbeat (marks autoDiscardable: false in Chromium TabLifecycleUnit)
  let bgPort = null;
  function connectBgPort() {
    try {
      bgPort = chrome.runtime.connect({ name: "gemini-mcp-keepalive" });
      bgPort.onDisconnect.addListener(() => {
        bgPort = null;
        setTimeout(connectBgPort, 3000);
      });
    } catch (_) {
      bgPort = null;
    }
  }
  connectBgPort();

  // ==================== 2. Missed MCP Code-Block Rescuer ====================
  // Detects whether Gemini is still actively generating a reply
  function isGeminiGenerating() {
    const stopSelectors = [
      'button[aria-label*="Stop"]',
      'button[aria-label*="停止"]',
      'button.stop-button',
      '[data-test-id="stop-button"]'
    ];
    for (const sel of stopSelectors) {
      const btn = document.querySelector(sel);
      if (btn && btn.offsetParent !== null) return true;
    }
    return false;
  }

  // Extract balanced JSON objects that belong to MCP SuperAssistant JSONL protocol
  function extractMcpJsonLines(rawText) {
    const objs = [];
    let i = 0;
    const n = rawText.length;
    while (i < n) {
      if (rawText[i] === "{") {
        const start = i;
        let depth = 1;
        let inStr = false;
        let esc = false;
        i++;
        while (i < n && depth > 0) {
          const ch = rawText[i];
          if (esc) {
            esc = false;
          } else if (ch === "\\" && inStr) {
            esc = true;
          } else if (ch === '"') {
            inStr = !inStr;
          } else if (!inStr) {
            if (ch === "{") depth++;
            else if (ch === "}") depth--;
          }
          i++;
        }
        if (depth === 0) {
          const slice = rawText.slice(start, i);
          try {
            const parsed = JSON.parse(slice);
            if (
              parsed &&
              typeof parsed.type === "string" &&
              ["function_call_start", "description", "parameter", "function_call_end"].includes(parsed.type)
            ) {
              objs.push(JSON.stringify(parsed));
            }
          } catch (_) {}
        }
      } else {
        i++;
      }
    }
    const hasStart = objs.some((line) => line.includes('"function_call_start"'));
    const hasEnd = objs.some((line) => line.includes('"function_call_end"'));
    return hasStart && hasEnd ? objs.join("\n") : "";
  }

  function isInsideUserTurn(el) {
    return Boolean(
      el.closest(
        'user-query, .query-content, [data-turn-role="User"], [data-message-author-role="user"], .function-block'
      )
    );
  }

  const stableSnapshots = new WeakMap();

  function scanAndRescueMissedBlocks() {
    // Case 0: Auto-retry ONCE if a tool block hit a transient "Connection lost" / "server unavailable"
    // (e.g. MV3 service worker wake-up or local bridge hot-restart -> 0% of tool ran on server, safe to retry once after 2.8s)
    const errCards = Array.from(document.querySelectorAll(".function-block.exec-error"));
    for (const card of errCards) {
      if (card.getAttribute("data-mcp-conn-retried") === "1") continue;
      const errTxt = (card.textContent || "");
      if (
        errTxt.includes("Connection lost") ||
        errTxt.includes("MCP server is unavailable") ||
        errTxt.includes("Not connected")
      ) {
        const execBtn = card.querySelector(".execute-button");
        if (execBtn) {
          card.setAttribute("data-mcp-conn-retried", "1");
          setTimeout(() => {
            if (card.classList.contains("exec-error")) {
              execBtn.click();
              flashBadge("检测到瞬时断连，已自动重连并补跑工具");
            }
          }, 2800);
        }
      }
    }

    if (isGeminiGenerating()) return;

    // Case A: A <pre> block has complete function_call_start..function_call_end,
    // but MCP SuperAssistant missed the final syntax-highlighted span mutation after a Memory Recall card
    const pres = Array.from(document.querySelectorAll("pre"));
    for (const pre of pres) {
      if (isInsideUserTurn(pre)) continue;
      if (pre.getAttribute("data-mcp-guard-rescued") === "1") continue;

      const txt = (pre.textContent || "").trim();
      if (!txt) continue;
      const isCompleteJsonCall = txt.includes("function_call_start") && txt.includes("function_call_end");
      const isCompleteXmlCall = txt.includes("<function_calls>") && txt.includes("</function_calls>");
      if (!isCompleteJsonCall && !isCompleteXmlCall) continue;

      const blockId = pre.getAttribute("data-block-id");
      const renderedCard = blockId
        ? document.querySelector(`.function-block[data-block-id="${blockId}"]`)
        : null;

      // Already cleanly captured and has execute button (or already executed) -> leave untouched
      if (
        renderedCard &&
        (renderedCard.querySelector(".execute-button") ||
          renderedCard.classList.contains("exec-success") ||
          renderedCard.classList.contains("exec-error"))
      ) {
        continue;
      }

      // Wait 1 full tick of unchanged text so normal 50ms capture by MCP SuperAssistant always wins first
      const prev = stableSnapshots.get(pre);
      if (prev !== txt) {
        stableSnapshots.set(pre, txt);
        continue;
      }

      // Rescue! Remove stuck incomplete card if any, and replace <pre> with clean clone to fire MutationObserver
      if (renderedCard && !renderedCard.querySelector(".execute-button")) {
        renderedCard.remove();
      }
      const cleanJsonl = isCompleteJsonCall ? extractMcpJsonLines(txt) || txt : txt;
      const freshPre = document.createElement("pre");
      freshPre.setAttribute("data-mcp-guard-rescued", "1");
      const freshCode = document.createElement("code");
      freshCode.className = "language-jsonl";
      freshCode.textContent = cleanJsonl;
      freshPre.appendChild(freshCode);
      if (pre.parentNode) {
        pre.parentNode.replaceChild(freshPre, pre);
        flashBadge("已自动补捕记忆卡片后的工具块");
      }
    }

    // Case B: Gemini triggered a Memory Recall card and printed raw JSONL lines inside <p>/<div> outside any <pre>
    const responses = Array.from(
      document.querySelectorAll("model-response, message-content, .model-response-text, .response-content")
    );
    if (responses.length === 0) return;
    const latest = responses[responses.length - 1];
    if (latest.getAttribute("data-mcp-guard-raw-rescued") === "1") return;
    if (latest.querySelector(".function-block, pre[data-mcp-guard-rescued='1']")) return;

    // Check if any existing <pre> inside latest already holds function_call_start
    const hasPreCall = Array.from(latest.querySelectorAll("pre")).some((p) =>
      (p.textContent || "").includes("function_call_start")
    );
    if (hasPreCall) return;

    const fullTxt = (latest.textContent || "").trim();
    if (!fullTxt.includes("function_call_start") || !fullTxt.includes("function_call_end")) return;

    const prevResp = stableSnapshots.get(latest);
    if (prevResp !== fullTxt) {
      stableSnapshots.set(latest, fullTxt);
      return;
    }

    const extracted = extractMcpJsonLines(fullTxt);
    if (!extracted) return;

    latest.setAttribute("data-mcp-guard-raw-rescued", "1");
    const injectedPre = document.createElement("pre");
    injectedPre.setAttribute("data-mcp-guard-rescued", "1");
    const injectedCode = document.createElement("code");
    injectedCode.className = "language-jsonl";
    injectedCode.textContent = extracted;
    injectedPre.appendChild(injectedCode);
    latest.appendChild(injectedPre);
    flashBadge("已自动提取裸文本工具调用并触发执行");
  }

  // Web Worker timer (immune to main-thread background tab clamping) drives both port ping and block rescue
  let tickCount = 0;
  function onHeartbeatTick() {
    tickCount++;
    if (tickCount % 12 === 0 && bgPort) {
      try {
        bgPort.postMessage({ type: "PING", ts: Date.now() });
      } catch (_) {}
    }
    scanAndRescueMissedBlocks();
  }

  try {
    const workerBlob = new Blob(
      ["setInterval(() => postMessage(1), 1400);"],
      { type: "application/javascript" }
    );
    const worker = new Worker(URL.createObjectURL(workerBlob));
    worker.onmessage = onHeartbeatTick;
  } catch (_) {
    setInterval(onHeartbeatTick, 1400);
  }

  // Tiny unobtrusive status toast in bottom-left when loaded or rescuing
  let badgeEl = null;
  function flashBadge(text) {
    try {
      if (!badgeEl) {
        badgeEl = document.createElement("div");
        badgeEl.style.cssText =
          "position:fixed;left:14px;bottom:14px;z-index:2147483647;padding:5px 10px;border-radius:999px;" +
          "font-size:12px;font-family:system-ui,sans-serif;background:rgba(16,185,129,0.92);color:#fff;" +
          "box-shadow:0 2px 8px rgba(0,0,0,0.2);pointer-events:none;transition:opacity 0.4s ease;";
        document.body.appendChild(badgeEl);
      }
      badgeEl.textContent = "🛡️ " + text;
      badgeEl.style.opacity = "1";
      clearTimeout(badgeEl._hideTimer);
      badgeEl._hideTimer = setTimeout(() => {
        if (badgeEl) badgeEl.style.opacity = "0.28";
      }, 3500);
    } catch (_) {}
  }

  if (document.body) {
    flashBadge("MCP后台常驻保活 · 防记忆卡漏捕已激活");
  } else {
    window.addEventListener("DOMContentLoaded", () => flashBadge("MCP后台常驻保活 · 防记忆卡漏捕已激活"));
  }
})();
