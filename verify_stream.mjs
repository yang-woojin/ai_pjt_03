import assert from "node:assert/strict";
import { ReadableStream } from "node:stream/web";
import { readEventStream } from "./frontend/stream.mjs";

const source = ': keep-alive\r\n\r\nevent: progress\r\ndata: {"title":"영화 상세 조회","sequence":1}\r\n\r\nevent: result\ndata: {"message":"처리 완료"}\n\n';
const bytes = new TextEncoder().encode(source);
const stream = new ReadableStream({
  start(controller) {
    for (let offset = 0; offset < bytes.length; offset += 3) controller.enqueue(bytes.slice(offset, offset + 3));
    controller.close();
  },
});
const received = [];
await readEventStream({ body: stream }, (type, data) => received.push({ type, data }));
assert.deepEqual(received, [
  { type: "progress", data: { title: "영화 상세 조회", sequence: 1 } },
  { type: "result", data: { message: "처리 완료" } },
]);
const malformed = new ReadableStream({
  start(controller) {
    controller.enqueue(new TextEncoder().encode("event: progress\ndata: invalid-json\n\n"));
    controller.close();
  },
});
await assert.rejects(readEventStream({ body: malformed }, () => {}), /실행 상태 응답/);
console.log("SSE UTF-8 chunk boundaries, CRLF, heartbeat, frame ordering and invalid JSON checks passed");
