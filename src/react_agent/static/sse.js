/**
 * 首页与管理台共用的 JSON 事件流解析器。每条流独立创建实例，依次等待 push 和 finish。
 * @param {(event: {type: string, data: unknown}) => void | Promise<void>} onEvent
 * @returns {{push: (text: string) => Promise<void>, finish: () => Promise<void>}}
 */
function createSseParser(onEvent) {
  // 使用逐行状态机解析 SSE。网络 chunk 可以在任意字节位置截断，甚至把 \r\n
  // 拆到两个 chunk 中；逐行处理比按“双换行正则”切块更稳定，尤其适用于 Safari。
  let textBuffer = "";
  let endedWithCR = false;
  let eventType = "message";
  let dataLines = [];

  async function dispatchEvent() {
    if (!dataLines.length) {
      eventType = "message";
      return;
    }
    const rawData = dataLines.join("\n");
    const currentType = eventType;
    eventType = "message";
    dataLines = [];
    await onEvent({
      type: currentType,
      data: JSON.parse(rawData),
    });
  }

  async function processLine(line) {
    if (line === "") {
      await dispatchEvent();
      return;
    }
    if (line.startsWith(":")) return;
    const separator = line.indexOf(":");
    const field = separator === -1 ? line : line.slice(0, separator);
    let value = separator === -1 ? "" : line.slice(separator + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") eventType = value;
    if (field === "data") dataLines.push(value);
  }

  return {
    async push(text) {
      if (!text) return;
      // 上一块末尾的 CR 已经换行，下一块开头的 LF 不应再触发一次空行派发。
      if (endedWithCR && text.startsWith("\n")) text = text.slice(1);
      endedWithCR = text.endsWith("\r");
      textBuffer += text;
      // SSE 允许 CRLF、单独 CR 或单独 LF。只处理已经拥有行结束符的内容，
      // 将最后一段保留到下一个网络 chunk，避免解析半行 JSON。
      const lines = textBuffer.split(/\r\n|\r|\n/);
      textBuffer = lines.pop() || "";
      for (const line of lines) {
        await processLine(line);
      }
    },
    async finish() {
      if (textBuffer) {
        await processLine(textBuffer);
        textBuffer = "";
      }
      await dispatchEvent();
    },
  };
}
