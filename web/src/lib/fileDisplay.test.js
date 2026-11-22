import test from "node:test";
import assert from "node:assert/strict";

import { getFileDisplayName } from "./fileDisplay.js";

test("优先使用后端返回的 display_name", () => {
  assert.equal(
    getFileDisplayName({ name: "abcdef12/video.mp4", display_name: "video.mp4" }),
    "video.mp4"
  );
});

test("没有 display_name 时兜底去掉 8 位任务目录前缀", () => {
  assert.equal(getFileDisplayName({ name: "abcdef12/video.mp4" }), "video.mp4");
});

test("普通目录不误删前缀", () => {
  assert.equal(getFileDisplayName({ name: "plain/other.mp4" }), "plain/other.mp4");
});

test("非十六进制目录也保留", () => {
  assert.equal(getFileDisplayName({ name: "downloads/video.mp4" }), "downloads/video.mp4");
});
