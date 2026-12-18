"use strict";

for (const button of document.querySelectorAll("button[aria-controls]")) {
  const source = document.getElementById(button.getAttribute("aria-controls"));
  const status = button.parentElement.querySelector('[role="status"]');
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(source.textContent);
      status.textContent = "已复制";
    } catch {
      // 剪贴板权限可能被浏览器或嵌入页限制，仍可用系统复制操作。
      const selection = window.getSelection();
      if (selection) {
        selection.selectAllChildren(source);
        status.textContent = "已选中，请手动复制";
      } else {
        status.textContent = "请手动选取并复制";
      }
    }
  });
}
