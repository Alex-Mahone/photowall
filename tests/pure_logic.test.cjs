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

const names = ["fmtDur", "durBucketOf", "rawStem", "rawPairDims", "rawPairResOk", "rawPairScore", "buildRawPairs", "edMatInv3", "edPerspGeom"];
const src = names.map(grabFunction).join("\n") + "\nmodule.exports={" + names.join(",") + "};";
const mod = { exports: {} };
const vmCtx = {
  module: mod, exports: mod.exports,
  ED: { cw: 2048, ch: 1365 },
  RAW_EXT: new Set(["arw", "cr2", "cr3", "nef", "dng", "raf", "orf", "rw2", "sr2", "pef", "srw", "3fr", "x3f"]),
  RAW_PAIR_RES_TOL: 1.25,
  settings: { rawPair: true },
  DATA: [],
  isVideo: x => ["mp4", "mov", "avi", "mkv"].includes(String(x.ext || "").toLowerCase()),
};
vm.runInNewContext(src, vmCtx);
const { fmtDur, durBucketOf, rawStem, rawPairResOk, buildRawPairs, edPerspGeom } = mod.exports;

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

test("RAW+JPEG 配对要求分辨率接近，低分辨率 JPG 不吞高分辨率 RAW", () => {
  const mk = (id, name, ext, w, h) => ({ id, name, path: "D:/lib/" + name, ext, w: 560, h: 374, ow: w, oh: h });
  const run = items => { vmCtx.DATA = items; vmCtx.settings.rawPair = true; buildRawPairs(); return items; };
  // 用户实际案例：1616×1080 JPG + 6048×4024 ARW 不应配对
  let j = mk("j1", "_DSC3402.JPG", "JPG", 1616, 1080), r = mk("r1", "_DSC3402.ARW", "ARW", 6048, 4024);
  assert.equal(rawPairResOk(r, j), false);
  run([j, r]);
  assert.equal(j._rawId, undefined);
  assert.equal(r._pairedTo, undefined);
  // 全尺寸 JPG 仍正常配对（含竖拍旋转后的宽高互换）
  j = mk("j2", "_DSC3403.JPG", "JPG", 6000, 4000); r = mk("r2", "_DSC3403.ARW", "ARW", 6048, 4024);
  run([j, r]);
  assert.equal(j._rawId, "r2");
  assert.equal(r._pairedTo, "j2");
  j = mk("j3", "_DSC3404.JPG", "JPG", 4000, 6000); r = mk("r3", "_DSC3404.ARW", "ARW", 6048, 4024);
  run([j, r]);
  assert.equal(j._rawId, "r3");
  // 同名多个 RAW 时选分辨率最接近的那份，不按数组顺序瞎配
  j = mk("j4", "_DSC3405.JPG", "JPG", 6000, 4000);
  const lo = mk("r4lo", "_DSC3405.DNG", "DNG", 1616, 1080), hi = mk("r4hi", "_DSC3405.ARW", "ARW", 6048, 4024);
  run([j, lo, hi]);
  assert.equal(j._rawId, "r4hi");
  assert.equal(lo._pairedTo, undefined);
  // 尺寸缺失时保留旧配对行为
  j = mk("j5", "_DSC3406.JPG", "JPG", 0, 0); r = mk("r5", "_DSC3406.ARW", "ARW", 6048, 4024);
  run([j, r]);
  assert.equal(j._rawId, "r5");
});

test("edPerspGeom 不受引导线顺序与端点方向影响", () => {
  const mk = (kind, x1, y1, x2, y2) => ({
    kind, x1: x1 / 911, y1: y1 / 583, x2: x2 / 911, y2: y2 / 583,
  });
  const v1 = mk("v", 319, 0, 345, 500);
  const v2 = mk("v", 580, 21, 605, 348);
  const h1 = mk("h", 103, 128, 910, 65);
  const h2 = mk("h", 107, 327, 910, 268);
  const rev = l => ({ ...l, x1: l.x2, y1: l.y2, x2: l.x1, y2: l.y1 });
  const base = edPerspGeom([v1, v2, h1, h2]);
  assert.ok(base);
  const variants = [
    [v2, v1, h1, h2],
    [rev(v1), v2, h1, h2],
    [v1, v2, h2, h1],
    [v1, rev(v2), rev(h1), rev(h2)],
  ];
  for (const ls of variants) {
    const g = edPerspGeom(ls);
    assert.ok(g);
    assert.ok(Math.abs(g.fit - base.fit) < 1e-9);
    assert.ok(Math.abs(g.mat[0] - base.mat[0]) < 1e-9);
  }
});