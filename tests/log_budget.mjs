// 主进程日志预算回归测试：用 vm + 假 fs 加载真实的 lagfix-main.cjs，
// 验证「超过预算自动删最旧」「不删今天活动文件」「非白名单文件不碰」
// 「14 天过期清理」「无权限时跳过继续删」「删除失败日志去重」。
// v0.4.6 追加：观测日志轮转为下一个空闲序号且不覆盖旧归档、序号排满时停止轮转、
// 预算清理按最旧删除多代归档、注入代码带源码地址与宿主版本。
// 不写磁盘、不需要 Electron。
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";
import readFile from "node:fs";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const { EventEmitter } = require("events");
const vm = require("node:vm");

const SRC = path.resolve(__dirname, "../plugins/zcode-lagfix/lagfix-main.cjs");
const source = readFile.readFileSync(SRC, "utf8");

const MB = 1024 * 1024;
let pass = 0;
let fail = 0;
function check(name, ok, detail) {
  if (ok) { pass++; console.log(`  [PASS] ${name}`); }
  else { fail++; console.log(`  [FAIL] ${name}  ${detail === undefined ? "" : detail}`); }
}

function todayName() {
  const d = new Date();
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `observe-${d.getFullYear()}${mm}${dd}.jsonl`;
}

// files: [{name, mb, ageMs, symlink?, dir?}]；deny: 删除会抛错的文件名集合
// opts.root: DATA_DIR 自身的属性 { symlink?, dir? }，默认普通目录
// opts.observeSrc: 假的观测器源码（给了才会真的走注入）
// opts.app.hostVersion: 宿主版本；"throw" 表示 getVersion 抛错，"none" 表示没有 getVersion
function createInstance(files, deny, opts) {
  const root = Object.assign({ symlink: false, dir: true }, (opts && opts.root) || {});
  const appOpts = Object.assign({ hostVersion: "4.1.2" }, (opts && opts.app) || {});
  const observeSrc = (opts && opts.observeSrc) || null;
  const rootPath = "C:/temp/fake-lagfix-runtime";
  const isRoot = (p) => String(p).replace(/\\/g, "/").toLowerCase() === rootPath.toLowerCase();
  const base = (p) => path.basename(String(p));
  const isObserveJs = (p) => base(p) === "lagfix-observe.js";
  // 真实 fs 的「文件不存在」带 code === "ENOENT"；轮转靠它判断序号是否空闲。
  const enoent = (p) => Object.assign(new Error("ENOENT " + p + ", no such file"), { code: "ENOENT" });
  const rootStat = () => ({
    size: 0,
    mtimeMs: Date.now(),
    isFile: () => root.dir,
    isDirectory: () => root.dir,
    isSymbolicLink: () => !!root.symlink,
  });
  const map = new Map();
  for (const f of files) {
    map.set(f.name, {
      name: f.name,
      size: Math.round(f.mb * MB),
      mtimeMs: Date.now() - (f.ageMs || 0),
      symlink: !!f.symlink,
      dir: !!f.dir,
    });
  }
  let lstatHook = null;
  const lstatErrors = new Map();      // 文件名 → lstat 抛出的错误（模拟权限不足等）
  const unlinked = [];
  const renamed = [];
  const overwritten = [];             // rename 时目标已存在（= 覆盖了旧文件）的文件名
  const logs = [];
  const appended = [];
  const settingsWrites = [];
  const codes = [];                   // 注入/采集时传给 executeJavaScript 的代码
  const appHandlers = {};
  let pumpCb = null;
  // 接下来这么多次落盘 / 改名抛错（模拟文件被占用、权限不足等一次性失败）。
  // 落盘失败可以限定文件名：log() 自己也经 appendFile 写 main.log，不能被误伤。
  let appendFailures = (opts && opts.failAppend) || 0;
  let appendFailName = (opts && opts.failAppendName) || null;
  let renameFailures = (opts && opts.failRename) || 0;

  const fsStub = {
    mkdirSync() {},
    readdirSync() { return Array.from(map.keys()); },
    statSync(p) {
      if (isRoot(p)) return rootStat();
      if (isObserveJs(p)) {
        if (observeSrc === null) throw enoent(p);
        return { size: observeSrc.length, mtimeMs: 1234, isFile: () => true };
      }
      const f = map.get(base(p));
      if (!f) throw enoent(p);
      return { size: f.size, mtimeMs: f.mtimeMs, isFile: () => !f.dir };
    },
    // 清理逻辑用 lstat + isFile/isSymbolicLink 做最后一道闸：符号链接、目录必须跳过。
    lstatSync(p) {
      if (isRoot(p)) return rootStat();
      const n = base(p);
      if (lstatErrors.has(n)) throw lstatErrors.get(n);
      const f = map.get(n);
      if (!f) throw enoent(p);
      if (lstatHook) lstatHook(f);
      return {
        size: f.size,
        mtimeMs: f.mtimeMs,
        isFile: () => !f.dir && !f.symlink,
        isSymbolicLink: () => !!f.symlink,
      };
    },
    readFileSync(p, enc) {
      if (isObserveJs(p)) {
        if (observeSrc === null) throw enoent(p);
        return observeSrc;
      }
      throw new Error("not needed: " + base(p));
    },
    renameSync(from, to) {
      const a = base(from), b = base(to);
      const f = map.get(a);
      if (!f) throw enoent(from);
      // 真实 rename 会替换已存在的目标；这里记下来，用例据此断言「没有覆盖任何归档」。
      if (map.has(b)) overwritten.push(b);
      map.delete(a);
      map.set(b, f);
      renamed.push([a, b]);
    },
    unlinkSync(p) {
      const n = base(p);
      if (deny && deny.has(n)) throw new Error("EPERM " + p);
      if (!map.delete(n)) throw enoent(p);
      unlinked.push(n);
    },
    writeFileSync(p, text) { settingsWrites.push([base(p), String(text)]); },
    promises: {
      appendFile(p, text) {
        const n = base(p);
        if (appendFailures > 0 && (!appendFailName || n === appendFailName)) {
          appendFailures--;
          return Promise.reject(Object.assign(new Error("EBUSY " + p), { code: "EBUSY" }));
        }
        appended.push([n, String(text)]);
        // 真实 appendFile 在文件不存在时会创建它；轮转测试依赖这一点。
        const f = map.get(n);
        if (f) f.size += String(text).length;
        else map.set(n, { size: String(text).length, mtimeMs: Date.now() });
        return Promise.resolve();
      },
      stat(p) {
        const f = map.get(base(p));
        return f ? Promise.resolve({ size: f.size }) : Promise.reject(enoent(p));
      },
      rename(from, to) {
        // 真实 rename 在线程池上执行，晚于同一轮里别的窗口的 stat：延后一拍再真正改名，
        // 这样「两个窗口同一轮都看到超限」的时序才复现得出来。
        return new Promise((resolve, reject) => {
          setTimeout(() => {
            if (renameFailures > 0) {
              renameFailures--;
              reject(Object.assign(new Error("EPERM " + to), { code: "EPERM" }));
              return;
            }
            try { fsStub.renameSync(from, to); resolve(); } catch (e) { reject(e); }
          }, 0);
        });
      },
    },
  };

  const httpsStub = { get() { throw new Error("本测试不应联网"); } };
  // 再开一个窗口：与主窗口同一轮采集、各自追加一条样本（轮转竞争要用两个窗口才复现得出来）。
  const mkWc = (id) => ({
    id,
    isDestroyed: () => false,
    getType: () => "window",
    isLoadingMainFrame: () => false,
    on() {},
    executeJavaScript(code) {
      codes.push(code);
      if (code.includes("__lagfixCollect")) {
        return Promise.resolve(JSON.stringify(instance.payload));
      }
      return Promise.resolve();
    },
  });
  const wc = mkWc(3);
  const wins = [{ webContents: wc }];
  const getVersion = appOpts.hostVersion === "none" ? undefined : () => {
    if (appOpts.hostVersion === "throw") throw new Error("version unavailable");
    return appOpts.hostVersion;
  };
  const electronStub = {
    app: {
      on(ev, fn) { appHandlers[ev] = fn; },
      relaunch() {},
      quit() {},
      getVersion,
    },
    BrowserWindow: { getAllWindows: () => wins.slice() },
    webContents: { getAllWebContents: () => [] },
  };

  const ctx = {
    require(name) {
      if (name === "fs") return fsStub;
      if (name === "path") return path;
      if (name === "https") return httpsStub;
      if (name === "electron") return electronStub;
      throw new Error("unexpected require " + name);
    },
    __dirname: "C:/temp/fake-lagfix-runtime",
    console: { error: (...a) => logs.push(a.join(" ")), log() {}, warn() {} },
    setInterval(fn) { pumpCb = fn; return { unref() {} }; },
    clearInterval() {},
    setTimeout() { return { unref() {} }; },
    clearTimeout() {},
    Buffer,
    URL,
    globalThis: null,
  };
  ctx.globalThis = ctx;

  vm.runInNewContext(source, ctx, { filename: SRC });
  if (!pumpCb) throw new Error("pump 未注册");

  const instance = {
    payload: { ver: "0.3.1", settings: { collectSec: 5 }, fix: {} },
    // 跑一个采集周期（同步触发 sweep，返回的 promise 由主进程异步写日志）
    collect(settings) {
      if (settings) instance.payload = Object.assign({}, instance.payload, { settings });
      pumpCb();
    },
    files: map,
    unlinked, renamed, overwritten, logs, appended, settingsWrites, codes, wc,
    appHandlers,
    // 模拟宿主事件（如 web-contents-created），走真实的挂载 → 注入链路
    emitApp(ev, ...args) { if (appHandlers[ev]) appHandlers[ev](...args); },
    setLstatHook(fn) { lstatHook = fn; },
    setLstatError(name, err) { lstatErrors.set(name, err); },
    addWindow(id) { const w = mkWc(id); wins.push({ webContents: w }); return w; },
    failAppend(n, name) { appendFailures = n; appendFailName = name || null; },
    failRename(n) { renameFailures = n; },
    totalBytes() {
      let t = 0;
      for (const [, f] of map) t += f.size;
      return t;
    },
  };
  return instance;
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const recent = 60 * 1000;              // 1 分钟前
const old = 3 * 86400000;              // 3 天前

(async () => {
  console.log("-- 超过预算：先删最旧，保留今天活动文件 --");
  {
    const today = todayName();
    const inst = createInstance([
      { name: "observe-20261101.jsonl", mb: 30, ageMs: old },
      { name: "observe-20261001.jsonl.1", mb: 25, ageMs: old - 1000 },
      { name: "main.log", mb: 10, ageMs: recent },
      { name: today, mb: 5, ageMs: 1000 },
      { name: "notes.txt", mb: 100, ageMs: old },   // 非白名单，永不动
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 20 });
    await wait(20);
    check("预算 20MB：删掉最旧的两个（30MB + 25MB 归档）",
      inst.unlinked.length === 2
      && inst.unlinked[0] === "observe-20261101.jsonl"
      && inst.unlinked[1] === "observe-20261001.jsonl.1",
      JSON.stringify(inst.unlinked));
    check("今天正在写的 observe 文件保留", inst.files.has(today));
    check("删除后白名单总量 <= 上限", (() => {
      let t = 0;
      for (const [n, f] of inst.files) if (n.startsWith("observe-") || /\.log/.test(n)) t += f.size;
      return t <= 20 * MB;
    })(), `${(inst.totalBytes() / MB).toFixed(1)}MB`);
    check("非白名单文件从不删除", inst.files.has("notes.txt"));
    check("删除动作写了日志", inst.logs.some((l) => /日志超预算（20MB）/.test(l)),
      inst.logs.join(" | "));
  }

  console.log("-- 未超预算：一个都不删 --");
  {
    const inst = createInstance([
      { name: "observe-20261101.jsonl", mb: 10, ageMs: old },
      { name: "main.log", mb: 8, ageMs: recent },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(20);
    check("20MB/50MB 以内不删除", inst.unlinked.length === 0, JSON.stringify(inst.unlinked));
  }

  console.log("-- 今天活动文件过大：只删旧的，不删活动文件 --");
  {
    const today = todayName();
    const inst = createInstance([
      { name: today, mb: 60, ageMs: 1000 },
      { name: "observe-20261101.jsonl", mb: 1, ageMs: old },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 20 });
    await wait(20);
    check("活动 observe 文件永远不进删除列表",
      !inst.unlinked.includes(today) && inst.files.has(today),
      `unlinked=${JSON.stringify(inst.unlinked)} hasToday=${inst.files.has(today)}`);
    // 活动文件超过 5MB 会轮转为 .1；轮转后由下一轮预算清理。
    const rotated = today + ".1";
    check("超大活动文件先轮转为 .1", inst.files.has(rotated),
      JSON.stringify(Array.from(inst.files.keys())));
    // v0.3.8：刚轮转的文件有 10 分钟保护，先把 mtime 推到 11 分钟前。
    const rot = inst.files.get(rotated);
    if (rot) rot.mtimeMs = Date.now() - 11 * 60 * 1000;
    inst.collect({ collectSec: 5, logMaxMB: 21 });
    await wait(20);
    check("下一轮预算删掉 .1 归档，今天的文件仍在",
      !inst.files.has(rotated) && inst.files.has(today),
      `unlinked=${JSON.stringify(inst.unlinked)}`);
    check("刚轮转不足 10 分钟的归档不删", (() => {
      const fresh = createInstance([
        { name: today, mb: 60, ageMs: 1000 },
        { name: today + ".1", mb: 5, ageMs: 60 * 1000 },
      ]);
      fresh.collect({ collectSec: 5, logMaxMB: 20 });
      return fresh.files.has(today + ".1");
    })());
  }

  console.log("-- 14 天过期：启动时清理（即使没超预算）--");
  {
    const inst = createInstance([
      { name: "observe-20260101.jsonl", mb: 1, ageMs: 20 * 86400000 },
      { name: "observe-20261110.jsonl", mb: 1, ageMs: 2 * 86400000 },
    ]);
    await wait(20);   // start() 里的 sweepOldLogs(14)
    check("20 天前的 observe 被清理，2 天前保留",
      !inst.files.has("observe-20260101.jsonl") && inst.files.has("observe-20261110.jsonl"),
      JSON.stringify(Array.from(inst.files.keys())));
  }

  console.log("-- 删除失败（权限/占用）：跳过并继续删其它 --");
  {
    const deny = new Set(["elevated-finalize.log.1"]);
    const inst = createInstance([
      { name: "elevated-finalize.log.1", mb: 10, ageMs: old },
      { name: "observe-20261101.jsonl", mb: 8, ageMs: old - 1000 },
    ], deny);
    inst.collect({ collectSec: 5, logMaxMB: 5 });
    await wait(20);
    check("权限不足的文件没删掉", inst.files.has("elevated-finalize.log.1"));
    check("跳过后仍继续删其它文件", inst.unlinked.includes("observe-20261101.jsonl"),
      JSON.stringify(inst.unlinked));
    check("记录了一次无法删除的日志",
      inst.logs.filter((l) => /无法删除日志/.test(l)).length === 1,
      inst.logs.join(" | "));

    // 再触发一次：同一文件仍删不掉，不应重复刷同一条日志
    inst.collect({ collectSec: 5, logMaxMB: 6 });
    await wait(20);
    check("同一个删不掉的文件不重复刷日志",
      inst.logs.filter((l) => /无法删除日志/.test(l)).length === 1,
      inst.logs.join(" | "));
  }

  console.log("-- 不可删文件本身大于预算：后面的可删文件仍要删 --");
  {
    const inst = createInstance([
      { name: "elevated-finalize.log.1", mb: 10, ageMs: old },
      { name: "observe-20261101.jsonl", mb: 1, ageMs: old - 1000 },
    ], new Set(["elevated-finalize.log.1"]));
    inst.collect({ collectSec: 5, logMaxMB: 5 });
    await wait(20);
    check("不可删文件大于预算时仍继续删后面的小文件",
      inst.unlinked.includes("observe-20261101.jsonl"),
      JSON.stringify(inst.unlinked));
    check("剩余量按磁盘真实占用记录（10MB，不是 1MB）",
      inst.logs.some((l) => /剩余 10MB/.test(l)), inst.logs.join(" | "));
  }

  console.log("-- 清理安全闸：只删本插件自己的普通文件 --");
  {
    const today = todayName();
    const inst = createInstance([
      { name: "observe-20200101.jsonl", mb: 5, ageMs: old, symlink: true },
      { name: "observe-20200102.jsonl", mb: 5, ageMs: old, dir: true },
      { name: "main.log", mb: 30, ageMs: old },          // 活动日志，受保护
      { name: "observe-20200103.jsonl", mb: 30, ageMs: old },
      { name: "user-data.txt", mb: 100, ageMs: old },    // 非本插件文件
      { name: "settings.json", mb: 100, ageMs: old },    // 设置文件
      { name: today, mb: 5, ageMs: 1000 },               // 今天活动 observe
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 5 });
    await wait(20);
    check("符号链接不删", inst.files.has("observe-20200101.jsonl"));
    check("目录不删", inst.files.has("observe-20200102.jsonl"));
    check("活动 main.log 不删", inst.files.has("main.log"));
    check("今天活动 observe 不删", inst.files.has(today));
    check("白名单里的旧 observe 才删", !inst.files.has("observe-20200103.jsonl"));
    check("用户文件 / 设置文件不动",
      inst.files.has("user-data.txt") && inst.files.has("settings.json"));
    check("只删白名单旧文件（旧 observe / 轮转归档），不误删其它",
      inst.unlinked.includes("observe-20200103.jsonl")
      && inst.unlinked.every((n) => n === "observe-20200103.jsonl" || n === "main.log.1")
      && !inst.unlinked.includes("main.log")
      && inst.files.has(today)
      && inst.files.has("user-data.txt") && inst.files.has("settings.json"),
      JSON.stringify(inst.unlinked));
  }

  console.log("-- 非法日期 / 最小年龄 / 目录安全 --");
  {
    const inst = createInstance([
      { name: "observe-99999999.jsonl", mb: 30, ageMs: old },
      { name: "observe-20261340.jsonl", mb: 30, ageMs: old },
      { name: "observe-20260229.jsonl", mb: 30, ageMs: old },  // 2026 非闰年
      { name: "observe-20261101.jsonl", mb: 30, ageMs: old },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 20 });
    await wait(20);
    check("名字像日志但日期非法的一律不删",
      inst.files.has("observe-99999999.jsonl")
      && inst.files.has("observe-20261340.jsonl")
      && inst.files.has("observe-20260229.jsonl"),
      JSON.stringify(inst.unlinked));
    check("真实日期的旧 observe 正常删除",
      !inst.files.has("observe-20261101.jsonl"));
  }

  {
    const inst = createInstance([
      { name: "main.log.1", mb: 30, ageMs: 5 * 60 * 1000 },
      { name: "observe-20261101.jsonl", mb: 30, ageMs: old },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 20 });
    await wait(20);
    check("不足 10 分钟的归档不删", inst.files.has("main.log.1"),
      JSON.stringify(inst.unlinked));
    inst.files.get("main.log.1").mtimeMs = Date.now() - 11 * 60 * 1000;
    // 改预算会立即触发一次清理（不受 60s 周期限制）。
    inst.collect({ collectSec: 5, logMaxMB: 21 });
    await wait(20);
    check("超过 10 分钟后才可删", !inst.files.has("main.log.1"),
      JSON.stringify(inst.unlinked));
  }

  {
    const inst = createInstance([
      { name: "observe-20261101.jsonl", mb: 30, ageMs: old },
    ], null, { root: { symlink: true } });
    inst.collect({ collectSec: 5, logMaxMB: 20 });
    await wait(20);
    check("运行目录是符号链接时不删任何文件",
      inst.files.has("observe-20261101.jsonl") && inst.unlinked.length === 0,
      JSON.stringify(inst.unlinked));
    check("目录不安全时写一条告警",
      inst.logs.some((l) => /日志目录不是普通目录/.test(l)), inst.logs.join(" | "));
  }

  {
    const inst = createInstance([
      { name: "observe-20261101.jsonl", mb: 30, ageMs: 20 * 86400000 },
    ], null, { root: { dir: false } });
    await wait(20);
    inst.collect({ collectSec: 5, logMaxMB: 20 });
    await wait(20);
    check("运行目录不是目录时 14 天清理与预算清理都跳过",
      inst.files.has("observe-20261101.jsonl") && inst.unlinked.length === 0,
      JSON.stringify(inst.unlinked));
  }

  {
    const inst = createInstance([
      { name: "observe-20261101.jsonl", mb: 30, ageMs: old },
      { name: "observe-20261102.jsonl", mb: 30, ageMs: old - 1000 },
    ]);
    const seen = new Map();
    inst.setLstatHook((f) => {
      const n = (seen.get(f.name) || 0) + 1;
      seen.set(f.name, n);
      // 第一次扫描 30MB；删前复核时变成 5MB → 已回到预算内，不该再删。
      if (f.name === "observe-20261101.jsonl" && n === 2) f.size = 5 * MB;
    });
    inst.collect({ collectSec: 5, logMaxMB: 40 });
    await wait(20);
    check("删前发现文件变小并已回到预算内时停止，不多删",
      inst.unlinked.length === 0
      && inst.files.has("observe-20261101.jsonl")
      && inst.files.has("observe-20261102.jsonl"),
      JSON.stringify(inst.unlinked));
  }

  console.log("-- 默认预算 50MB --");
  {
    const inst = createInstance([
      { name: "observe-20261001.jsonl", mb: 30, ageMs: old },
      { name: "observe-20261002.jsonl", mb: 30, ageMs: old - 1000 },
    ]);
    inst.collect({ collectSec: 5 });   // 不带 logMaxMB → 默认 50
    await wait(20);
    check("默认 50MB：60MB 只删到 <=50MB（删最旧 30MB）",
      inst.unlinked.length === 1 && inst.unlinked[0] === "observe-20261001.jsonl",
      JSON.stringify(inst.unlinked));
  }

  console.log("-- v0.4.6 观测日志轮转：改成下一个空闲序号，不覆盖旧归档 --");
  {
    const today = todayName();
    const inst = createInstance([{ name: today, mb: 6, ageMs: 1000 }]);
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(20);
    check("v0.4.6 第一次轮转：改成 .1", JSON.stringify(inst.renamed) === JSON.stringify([[today, today + ".1"]]),
      JSON.stringify(inst.renamed));
    inst.files.get(today).size = 6 * MB;       // 当前文件再次超过 5MB
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(20);
    check("v0.4.6 第二次轮转：改成 .2，.1 原样保留",
      JSON.stringify(inst.renamed) === JSON.stringify([[today, today + ".1"], [today, today + ".2"]])
        && inst.files.has(today + ".1") && inst.files.get(today + ".1").size === 6 * MB
        && inst.files.get(today + ".2").size === 6 * MB && inst.overwritten.length === 0,
      JSON.stringify({ renamed: inst.renamed, overwritten: inst.overwritten }));
    // .3 是悬空符号链接、.4 读不到（权限）：都算占用，跳到 .5；绝不隔着链接改名。
    inst.files.set(today + ".3", { name: today + ".3", size: 0, mtimeMs: Date.now(), symlink: true, dir: false });
    inst.setLstatError(today + ".4", Object.assign(new Error("EPERM"), { code: "EPERM" }));
    inst.files.get(today).size = 6 * MB;
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(20);
    check("v0.4.6 悬空符号链接与读不到的序号都算占用：跳到 .5",
      inst.renamed.length === 3 && inst.renamed[2][1] === today + ".5"
        && inst.files.has(today + ".3") && !inst.files.has(today + ".4") && inst.overwritten.length === 0,
      JSON.stringify({ renamed: inst.renamed, names: Array.from(inst.files.keys()) }));
    check("v0.4.6 .1 与 .2 都还在，内容没被覆盖",
      inst.files.get(today + ".1").size === 6 * MB && inst.files.get(today + ".2").size === 6 * MB);
  }

  console.log("-- v0.4.6 序号排满：不再轮转，继续写当前文件，只告警一次 --");
  {
    const today = todayName();
    const inst = createInstance([{ name: today, mb: 6, ageMs: 1000 }]);
    for (let i = 1; i <= 999; i++) {
      inst.files.set(today + "." + i, { name: today + "." + i, size: 1024, mtimeMs: Date.now() - i, symlink: false, dir: false });
    }
    inst.collect({ collectSec: 5, logMaxMB: 1000 });
    await wait(20);
    const lineLen = inst.appended.filter(([n]) => n === today).map(([, t]) => t.length)
      .reduce((a, b) => a + b, 0);
    check("v0.4.6 .1–.999 都被占用时不改名", inst.renamed.length === 0 && inst.overwritten.length === 0,
      JSON.stringify(inst.renamed));
    check("v0.4.6 样本继续写进当前文件", inst.files.get(today).size === 6 * MB + lineLen && lineLen > 0,
      `size=${inst.files.get(today).size} lineLen=${lineLen}`);
    check("v0.4.6 已有的归档一个都没被覆盖",
      Array.from({ length: 999 }, (_, k) => k + 1).every((i) => inst.files.get(today + "." + i).size === 1024));
    check("v0.4.6 写了一条「序号已排满」的运行日志",
      inst.logs.filter((l) => /日志归档序号已排满或读不到运行目录/.test(l)).length === 1, inst.logs.join(" | "));
    inst.collect({ collectSec: 5, logMaxMB: 1000 });
    await wait(20);
    check("v0.4.6 同一个文件再次超限时不重复告警",
      inst.logs.filter((l) => /日志归档序号已排满或读不到运行目录/.test(l)).length === 1 && inst.renamed.length === 0,
      inst.logs.join(" | "));
  }

  console.log("-- v0.4.6 多窗口：同一轮两个窗口都超限时只轮转一次，不覆盖、不报失败 --");
  {
    const today = todayName();
    const inst = createInstance([{ name: today, mb: 6, ageMs: 1000 }]);
    inst.addWindow(7);
    inst.collect({ collectSec: 5, logMaxMB: 50 });       // 两个窗口同一轮各追加一条
    await wait(40);
    const lines = inst.appended.filter(([n]) => n === today).map(([, t]) => t.length);
    check("v0.4.6 同一轮两个窗口只轮转一次（.1）",
      inst.renamed.length === 1 && inst.renamed[0][1] === today + ".1", JSON.stringify(inst.renamed));
    check("v0.4.6 .1 保留原来的 6MB，没有被后到的改名覆盖",
      inst.files.has(today + ".1") && inst.files.get(today + ".1").size === 6 * MB
        && inst.overwritten.length === 0,
      JSON.stringify({ size: inst.files.get(today + ".1") && inst.files.get(today + ".1").size,
        overwritten: inst.overwritten }));
    check("v0.4.6 两条样本都写进了轮转后的当前文件",
      lines.length === 2 && inst.files.get(today).size === lines.reduce((a, b) => a + b, 0),
      JSON.stringify({ lines: lines.length, size: inst.files.get(today) && inst.files.get(today).size }));
    check("v0.4.6 没有写「日志轮转失败」",
      !inst.logs.some((l) => /日志轮转失败/.test(l)), inst.logs.join(" | "));
  }

  console.log("-- v0.4.6 轮转序号只增不复用：清理删掉最旧的归档后，新归档不占用它让出的序号 --");
  {
    const today = todayName();
    // .1 已被预算清理删掉（按修改时间最旧先删），剩下的是更早的 .2、.3。
    const inst = createInstance([
      { name: today, mb: 6, ageMs: 1000 },
      { name: today + ".3", mb: 5, ageMs: 30 * 60 * 1000 },
      { name: today + ".2", mb: 5, ageMs: 60 * 60 * 1000 },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 100 });
    await wait(20);
    check("v0.4.6 最大序号是 .3 时新归档是 .4（不复用被删掉的 .1，序号始终代表新旧）",
      JSON.stringify(inst.renamed) === JSON.stringify([[today, today + ".4"]])
        && inst.files.get(today + ".4").size === 6 * MB
        && inst.files.get(today + ".2").size === 5 * MB && inst.files.get(today + ".3").size === 5 * MB
        && inst.overwritten.length === 0,
      JSON.stringify({ renamed: inst.renamed, names: Array.from(inst.files.keys()) }));
    inst.files.get(today).size = 6 * MB;
    inst.collect({ collectSec: 5, logMaxMB: 100 });
    await wait(20);
    check("v0.4.6 再轮转一次是 .5",
      inst.renamed.length === 2 && inst.renamed[1][1] === today + ".5" && inst.overwritten.length === 0,
      JSON.stringify(inst.renamed));
    // 目录里有同前缀但不是归档的文件（.bak、位数不同的序号）：下一个序号只看纯数字后缀。
    const mixed = createInstance([
      { name: today, mb: 6, ageMs: 1000 },
      { name: today + ".2.bak", mb: 1, ageMs: 1000 },
      { name: today + ".07", mb: 1, ageMs: 1000 },
    ]);
    mixed.collect({ collectSec: 5, logMaxMB: 100 });
    await wait(20);
    check("v0.4.6 同前缀的非归档文件不算序号：.07 之后的新归档是 .8，.2.bak 不动",
      mixed.renamed.length === 1 && mixed.renamed[0][1] === today + ".8"
        && mixed.files.has(today + ".2.bak") && mixed.files.has(today + ".07")
        && mixed.overwritten.length === 0,
      JSON.stringify({ renamed: mixed.renamed, names: Array.from(mixed.files.keys()) }));
  }

  console.log("-- v0.4.6 落盘链的失败路径：一次失败不停掉后面的落盘 --");
  {
    const today = todayName();
    const inst = createInstance([{ name: today, mb: 0.1, ageMs: 1000 }]);
    inst.failAppend(1, today);
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(20);
    check("v0.4.6 落盘失败写一条运行日志",
      inst.logs.filter((l) => /日志落盘失败/.test(l)).length === 1, inst.logs.join(" | "));
    check("v0.4.6 失败的那一条没有写进去", !inst.appended.some(([n]) => n === today));
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(20);
    check("v0.4.6 落盘失败后下一条样本照常写入（一次失败不让整条链停摆）",
      inst.appended.filter(([n]) => n === today).length === 1, JSON.stringify(inst.appended.map(([n]) => n)));
    check("v0.4.6 失败日志不重复", inst.logs.filter((l) => /日志落盘失败/.test(l)).length === 1,
      inst.logs.join(" | "));
  }
  {
    const today = todayName();
    const inst = createInstance([{ name: today, mb: 6, ageMs: 1000 }]);
    inst.failRename(1);
    inst.collect({ collectSec: 5, logMaxMB: 50 });
    await wait(40);
    const lineLen = inst.appended.filter(([n]) => n === today).map(([, t]) => t.length)
      .reduce((a, b) => a + b, 0);
    check("v0.4.6 改名失败时样本仍写进当前文件",
      inst.renamed.length === 0 && lineLen > 0 && inst.files.get(today).size === 6 * MB + lineLen,
      JSON.stringify({ renamed: inst.renamed, size: inst.files.get(today).size, lineLen }));
    check("v0.4.6 改名失败写一条「日志轮转失败」",
      inst.logs.filter((l) => /日志轮转失败/.test(l)).length === 1, inst.logs.join(" | "));
    inst.collect({ collectSec: 5, logMaxMB: 50 });      // 当前文件仍超限：下一次照常轮转
    await wait(40);
    check("v0.4.6 改名失败后的下一次轮转照常进行（.1）",
      inst.renamed.length === 1 && inst.renamed[0][1] === today + ".1" && inst.overwritten.length === 0,
      JSON.stringify(inst.renamed));
  }

  console.log("-- v0.4.6 预算清理与 14 天清理：多代归档按最旧删除，当前文件不删 --");
  {
    const today = todayName();
    const inst = createInstance([
      { name: today, mb: 5, ageMs: 1000 },
      { name: today + ".1", mb: 6, ageMs: 11 * 60 * 1000 },
      { name: today + ".2", mb: 6, ageMs: 12 * 60 * 1000 },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 10 });
    await wait(20);
    check("v0.4.6 归档合计 12MB 超 10MB：只删最旧的 .2，回到预算内就停",
      JSON.stringify(inst.unlinked) === JSON.stringify([today + ".2"])
        && inst.files.has(today + ".1") && inst.files.has(today),
      JSON.stringify(inst.unlinked));
    const tight = createInstance([
      { name: today, mb: 5, ageMs: 1000 },
      { name: today + ".1", mb: 6, ageMs: 11 * 60 * 1000 },
      { name: today + ".2", mb: 6, ageMs: 12 * 60 * 1000 },
    ]);
    tight.collect({ collectSec: 5, logMaxMB: 5 });
    await wait(20);
    check("v0.4.6 上限 5MB：.2、.1 依次删除，今天的当前文件始终保留",
      JSON.stringify(tight.unlinked) === JSON.stringify([today + ".2", today + ".1"]) && tight.files.has(today),
      JSON.stringify(tight.unlinked));
    const fresh = createInstance([
      { name: today, mb: 5, ageMs: 1000 },
      { name: today + ".1", mb: 6, ageMs: 60 * 1000 },     // 刚轮转不到 10 分钟
      { name: today + ".2", mb: 6, ageMs: 12 * 60 * 1000 },
    ]);
    fresh.collect({ collectSec: 5, logMaxMB: 5 });
    await wait(20);
    check("v0.4.6 刚轮转不足 10 分钟的归档仍然不删",
      JSON.stringify(fresh.unlinked) === JSON.stringify([today + ".2"]) && fresh.files.has(today + ".1"),
      JSON.stringify(fresh.unlinked));
  }
  {
    // 序号位数不同：.10 按字符串会排在 .2 前面；清理按修改时间，不按文件名。
    const inst = createInstance([
      { name: "observe-20261101.jsonl.10", mb: 12, ageMs: old - 1000 },   // 更新，但文件名排在前面
      { name: "observe-20261101.jsonl.2", mb: 12, ageMs: old },
    ]);
    inst.collect({ collectSec: 5, logMaxMB: 15 });
    await wait(20);
    check("v0.4.6 .2 比 .10 更旧时先删 .2（按时间不按文件名）",
      JSON.stringify(inst.unlinked) === JSON.stringify(["observe-20261101.jsonl.2"])
        && inst.files.has("observe-20261101.jsonl.10"),
      JSON.stringify(inst.unlinked));
  }
  {
    const inst = createInstance([
      { name: "observe-20260101.jsonl.3", mb: 1, ageMs: 20 * 86400000 },
      { name: "observe-20261110.jsonl.7", mb: 1, ageMs: 2 * 86400000 },
      { name: "observe-20261111.jsonl.bak", mb: 1, ageMs: 20 * 86400000 },      // 后缀不是数字：不认，不动
    ]);
    await wait(20);   // start() 里的 sweepOldLogs(14)
    check("v0.4.6 14 天清理：过期归档删除，近期归档与不合规名字保留",
      !inst.files.has("observe-20260101.jsonl.3") && inst.files.has("observe-20261110.jsonl.7")
        && inst.files.has("observe-20261111.jsonl.bak"),
      JSON.stringify(Array.from(inst.files.keys())));
  }

  console.log("-- v0.4.6 注入：源码地址与宿主版本 --");
  const OBS_SRC = "var __lagfixSmokeObserveSource = 1;\n";
  const injectedCode = (inst) => inst.codes.find((c) => c.includes("__lagfixSmokeObserveSource")) || "";
  {
    const inst = createInstance([], null, { observeSrc: OBS_SRC });
    inst.emitApp("web-contents-created", {}, inst.wc);
    await wait(5);
    const code = injectedCode(inst);
    check("v0.4.6 窗口创建后真的注入了观测器源码", code.includes(OBS_SRC));
    check("v0.4.6 注入代码以源码地址行结尾（前面是换行）",
      code.endsWith("\n//# sourceURL=lagfix-observe.js\n"), JSON.stringify(code.slice(-40)));
    check("v0.4.6 前置片段依次写运行目录与宿主版本",
      /^window\.__lagfixDataDir="[^"]*";window\.__lagfixHost="4\.1\.2";\n/.test(code),
      JSON.stringify(code.slice(0, 120)));
    const preludeEnd = code.indexOf("\n") + 1;
    check("v0.4.6 前置片段之后紧跟观测器源码，且只出现一次",
      code.indexOf(OBS_SRC) === preludeEnd && code.split(OBS_SRC).length === 2);
    check("v0.4.6 源码地址只拼在末尾，观测器源码里没有第二个",
      code.split("//# sourceURL=lagfix-observe.js").length === 2);
    check("v0.4.6 启动日志带宿主版本",
      inst.logs.some((l) => /v0\.4\.6 加载器已启动（宿主 4\.1\.2；/.test(l)), inst.logs.join(" | "));
    // 注入只认窗口类型；别的类型不注入。
    check("v0.4.6 同一个窗口只注入一次（重复事件不重复注入）",
      (inst.emitApp("web-contents-created", {}, inst.wc), inst.codes.filter((c) => c.includes(OBS_SRC)).length === 1));
  }
  {
    for (const [label, hostVersion, expected] of [
      ["getVersion 抛错", "throw", "null"],
      ["没有 getVersion", "none", "null"],
      ["版本不是字符串", 41230, "null"],
      ["版本是空串", "", "null"],
    ]) {
      const inst = createInstance([], null, { observeSrc: OBS_SRC, app: { hostVersion } });
      inst.emitApp("web-contents-created", {}, inst.wc);
      await wait(5);
      const code = injectedCode(inst);
      check(`v0.4.6 ${label}：宿主版本写 ${expected}，注入照常进行`,
        code.includes(OBS_SRC) && code.startsWith('window.__lagfixDataDir=')
          && code.includes(`window.__lagfixHost=${expected};\n`)
          && code.endsWith("\n//# sourceURL=lagfix-observe.js\n"),
        JSON.stringify(code.slice(0, 120)));
    }
    const long = createInstance([], null, { observeSrc: OBS_SRC, app: { hostVersion: "4.1.2-" + "x".repeat(80) } });
    long.emitApp("web-contents-created", {}, long.wc);
    await wait(5);
    check("v0.4.6 宿主版本最多 32 个字符",
      injectedCode(long).includes(`window.__lagfixHost=${JSON.stringify(("4.1.2-" + "x".repeat(80)).slice(0, 32))};\n`));
    const broken = createInstance([], null, { observeSrc: "var {{{ this is not javascript" });
    broken.emitApp("web-contents-created", {}, broken.wc);
    await wait(5);
    check("v0.4.6 语法预检不过的源码绝不注入",
      broken.codes.every((c) => !c.includes("this is not javascript")),
      JSON.stringify(broken.codes.map((c) => c.slice(0, 40))));
    // 光是「没注入」还不够：得留下原因，排查时才看得出是脚本坏了而不是没走到注入。
    check("v0.4.6 预检失败写进运行日志与 inject.log（不是静默跳过）",
      broken.logs.some((l) => /observe 脚本不可用/.test(l))
      && broken.appended.some(([n, t]) => n === "inject.log" && /ok=false why=observe-src-unavailable/.test(t)),
      JSON.stringify({ logs: broken.logs.slice(0, 3), appended: broken.appended }));
  }

  console.log(`== 结果： ${fail ? "FAIL(" + fail + ")" : "PASS"} (${pass} passed) ==`);
  process.exit(fail ? 1 : 0);
})();
