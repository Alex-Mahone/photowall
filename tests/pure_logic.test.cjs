// 纯函数回归：直接从 tag_gallery.html 提取函数源码，在 Node 里跑断言（node --test）。
// 不启动浏览器、不碰数据；改坏这些规则时提交前就能发现。
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const html = fs.readFileSync(path.join(__dirname, "..", "app", "tag_gallery.html"), "utf8");

function grabFunction(name) {
  const sig = "function " + name + "(";
  const start = html.indexOf(sig);
  assert.ok(start >= 0, "tag_gallery.html 里找不到函数 " + name);
  let i = html.indexOf("{", start);
  let depth = 0, quote = "", esc = false;
  for (; i < html.length; i++) {
    const ch = html[i];
    if (quote) {
      if (esc) { esc = false; continue; }
      if (ch === "\\") { esc = true; continue; }
      if (ch === quote) quote = "";
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") { quote = ch; continue; }
    if (ch === "{") depth++;
    else if (ch === "}") { depth--; if (depth === 0) return html.slice(start, i + 1); }
  }
  throw new Error("函数提取失败：" + name);
}

const names = ["fmtDur", "durBucketOf", "rawStem"];
const src = names.map(grabFunction).join("\n") + "\nmodule.exports={" + names.join(",") + "};";
const mod = { exports: {} };
vm.runInNewContext(src, { module: mod, exports: mod.exports });
const { fmtDur, durBucketOf, rawStem } = mod.exports;

test("fmtDur 格式化时长", () => {
  assert.equal(fmtDur(0), "0:00");
  assert.equal(fmtDur(65), "1:05");
  assert.equal(fmtDur(3600), "1:00:00");
  assert.equal(fmtDur(3665), "1:01:05");
  assert.equal(fmtDur(-3), "0:00");
});

test("durBucketOf 时长分桶边界", () => {
  assert.equal(durBucketOf(0), "na");
  assert.equal(durBucketOf(5), "s");
  assert.equal(durBucketOf(6), "ss");
  assert.equal(durBucketOf(30), "ss");
  assert.equal(durBucketOf(31), "sm");
  assert.equal(durBucketOf(120), "sm");
  assert.equal(durBucketOf(121), "lm");
  assert.equal(durBucketOf(600), "lm");
  assert.equal(durBucketOf(601), "xl");
});

test("rawStem 统一 RAW 与 iOS 导出副本尾巴", () => {
  assert.equal(rawStem("A.arw"), "a");
  assert.equal(rawStem("A_1_100_o.jpeg"), "a");
  assert.equal(rawStem("DSC_0001.ARW"), "dsc_0001");
  assert.equal(rawStem("DSC_0001_1_105_c.jpeg"), "dsc_0001");
});