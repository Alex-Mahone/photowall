// 大库合成基准：从 tag_gallery.html 提取 searchHay 的缓存逻辑，构造 27,000 条元数据，
// 测「首次冷建搜索串」与「命中缓存后的关键词查找」耗时，用来发现性能回退。
// 用法：node tests/bench_large_search.cjs
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const html = fs.readFileSync(path.join(__dirname, "..", "app", "tag_gallery.html"), "utf8");

function grabFunction(name) {
  const sig = "function " + name + "(";
  const start = html.indexOf(sig);
  if (start < 0) throw new Error("找不到函数 " + name);
  let i = html.indexOf("{", start), depth = 0, quote = "", esc = false;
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
  throw new Error("提取失败：" + name);
}

const src = [
  "const _searchHay=new WeakMap();",
  grabFunction("_sameTagList"),
  grabFunction("searchHay"),
  "module.exports={searchHay};",
].join("\n");
const mod = { exports: {} };
vm.runInNewContext(src, { module: mod, exports: mod.exports, WeakMap });
const { searchHay } = mod.exports;

const N = 27000;
const DATA = new Array(N);
for (let i = 0; i < N; i++) {
  DATA[i] = {
    id: "id" + i,
    name: "DSC_" + String(i).padStart(5, "0") + ".JPG",
    cat: i % 3 ? "01_拍摄照片" : "02_拍摄视频",
    ext: i % 3 ? "jpg" : "mp4",
    note: i % 50 === 0 ? "iPhone 随拍 备注" : "",
    tags: i % 7 === 0 ? ["旅行", "风景"] : [],
    place: i % 11 === 0 ? "浙江 · 杭州" : "",
    near: "",
    cam: i % 5 === 0 ? "Apple iPhone 15 Pro" : "SONY ILCE-7M2",
    lens: i % 4 === 0 ? "FE 24-70mm F2.8 GM" : "",
  };
}

function bench(label, fn) {
  const t0 = performance.now();
  const n = fn();
  const ms = performance.now() - t0;
  console.log(`${label}: ${ms.toFixed(1)} ms (hits=${n})`);
  return ms;
}

const cold = bench("首次冷建 27000 条搜索串", () => DATA.reduce((n, x) => n + (searchHay(x).includes("p01") ? 1 : 0), 0));
const warm = bench("缓存命中后关键词查找", () => DATA.reduce((n, x) => n + (searchHay(x).includes("iphone") ? 1 : 0), 0));
const warm2 = bench("缓存命中第二次查找", () => DATA.reduce((n, x) => n + (searchHay(x).includes("杭州") ? 1 : 0), 0));

if (!Number.isFinite(cold) || cold < 0) throw new Error("冷建耗时异常");
if (warm > 1000 || warm2 > 1000) throw new Error("缓存查找耗时超过 1000ms，疑似回退");
console.log("OK: 合成 27,000 条元数据基准通过");