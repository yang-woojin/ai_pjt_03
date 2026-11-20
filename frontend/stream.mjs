// UTF-8 문자와 SSE 프레임이 서로 다른 네트워크 청크에 나뉘어도 순서대로 읽는다.
export async function readEventStream(response, onEvent) {
  if (!response.body) throw new Error("실행 상태를 받을 수 없어요. 다시 시도해 주세요.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      buffer = buffer.replaceAll("\r\n", "\n");
      let end;
      while ((end = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        let type = "message";
        const data = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) type = line.slice(6).trim();
          if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
        }
        if (!data.length) continue;
        let parsed;
        try {
          parsed = JSON.parse(data.join("\n"));
        } catch {
          throw new Error("실행 상태 응답을 읽지 못했어요. 다시 시도해 주세요.");
        }
        await onEvent(type, parsed);
      }
      if (done) return;
    }
  } finally {
    reader.releaseLock();
  }
}
