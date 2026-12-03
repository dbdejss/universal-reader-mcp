async function render() {
  const { status = {}, history = [] } = await chrome.storage.local.get(["status", "history"]);
  document.getElementById("dot").classList.toggle("on", !!status.connected);
  document.getElementById("state").textContent = status.connected ? "已连接桥接服务" : "未连接";
  document.getElementById("msg").textContent = status.message || "";
  const ul = document.getElementById("history");
  ul.innerHTML = "";
  if (!history.length) {
    ul.innerHTML = "<li>暂无</li>";
    return;
  }
  for (const h of history) {
    const li = document.createElement("li");
    li.className = h.ok ? "ok" : "fail";
    li.textContent = (h.ok ? "✓ " : "✗ ") + (h.title || h.url) + (h.ok ? "" : "：" + (h.error || ""));
    ul.appendChild(li);
  }
}

document.getElementById("options").addEventListener("click", () => chrome.runtime.openOptionsPage());
render();
