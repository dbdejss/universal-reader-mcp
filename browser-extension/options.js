const $ = (id) => document.getElementById(id);

chrome.storage.local.get(["bridgeUrl", "token"]).then(({ bridgeUrl, token }) => {
  $("bridgeUrl").value = bridgeUrl || "http://127.0.0.1:8765";
  $("token").value = token || "";
});

$("save").addEventListener("click", async () => {
  const bridgeUrl = $("bridgeUrl").value.trim().replace(/\/+$/, "") || "http://127.0.0.1:8765";
  const token = $("token").value.trim();
  await chrome.storage.local.set({ bridgeUrl, token });
  await chrome.runtime.sendMessage({ type: "reconnect" });
  $("msg").textContent = "已保存，正在连接…";
  setTimeout(async () => {
    const { status = {} } = await chrome.storage.local.get("status");
    $("msg").textContent = status.connected ? "✅ 已连接桥接服务" : "⚠️ " + (status.message || "未连接");
  }, 1500);
});
