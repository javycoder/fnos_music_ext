/* static/app.js 的 Node 行为测试 —— 零 npm 依赖，node 原生 assert。
 *
 * 背景：musicbox CLI 的 auth 接口返回 {ok, data:{...}} 信封结构（与
 * netease_login.sh / proxy/tests/test_musicbox_service.py 的契约一致），
 * 前端 pollQr/checkQrStatus 必须从 data.code 取扫码状态码。
 * 本文件用最小 DOM/fetch 桩直接加载 app.js 驱动真实函数，防止信封解析回归。
 */
"use strict";

const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

/* ------------------------------------------------ 最小 DOM/浏览器桩 -------- */
function stubEl() {
  const classes = new Set();
  const listeners = {};
  const attrs = new Map();
  return {
    hidden: false, textContent: "", innerHTML: "", className: "", value: "",
    checked: false, disabled: false, dataset: {}, _t: null, style: {},
    get src() { return attrs.get("src") || ""; },
    set src(v) { attrs.set("src", String(v)); },
    hasAttribute(name) { return attrs.has(name); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    setAttribute(name, v) { attrs.set(name, String(v)); },
    removeAttribute(name) { attrs.delete(name); },
    classList: {
      add(...c) { c.forEach((x) => classes.add(x)); },
      remove(...c) { c.forEach((x) => classes.delete(x)); },
      toggle(c, force) {
        if (force === undefined) { classes.has(c) ? classes.delete(c) : classes.add(c); }
        else if (force) { classes.add(c); }
        else { classes.delete(c); }
      },
      contains(c) { return classes.has(c); },
    },
    contains(child) { return child === this || !!(this._children && this._children.includes(child)); },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    appendChild(child) { (this._children = this._children || []).push(child); return child; },
    replaceChildren(...children) { this._children = children; },
    removeChild(child) { return child; },
    remove() {},
    // 测试用：手动触发某类事件监听器（真实 DOM 的 input/change 事件在此不可用）
    dispatch(type, props = {}) { return Promise.all((listeners[type] || []).slice().map((fn) => fn({ type, ...props }))); },
    get options() {
      return Array.from(this.innerHTML.matchAll(/<option value="([^"]*)"/g), (match) => ({ value: match[1] }));
    },
    focus() { document.activeElement = this; },
    // 测试用：重置标量状态但保留元素身份与监听器——app.js 在加载期把监听器
    // 绑到元素上，元素必须终身同一个对象（真实 DOM 亦如此），不能整体换新
    _resetState() {
      classes.clear();
      attrs.clear();
      this.hidden = false; this.textContent = ""; this.innerHTML = "";
      this.className = ""; this.value = ""; this.checked = false;
      this.disabled = false; this.dataset = {}; this._t = null;
    },
    querySelectorAll() { return []; },
    get content() { return { cloneNode: () => ({ nodeName: "help-content" }) }; },
  };
}

const els = new Map();
// querySelectorAll 注册表：app.js 的 $$ 只在个别选择器上需要多元素（如 .nav-dot），
// 未注册的选择器返回 []（保持既有用例行为）
const qsaRegistry = new Map();

global.document = {
  querySelector(sel) {
    if (sel.startsWith("template[data-help-id=")) {
      const wanted = sel.slice('template[data-help-id="'.length, -2);
      return (global.helpTemplates || []).find((tpl) => tpl.dataset.helpId === wanted) || null;
    }
    if (!els.has(sel)) els.set(sel, stubEl());
    return els.get(sel);
  },
  querySelectorAll(sel) { return qsaRegistry.get(sel) || []; },
  createElement() {
    // 关于页日志导出用的 <a download> 桩：记录点击与 download 文件名
    const el = stubEl();
    el._clicked = 0;
    el.click = () => { el._clicked += 1; };
    return el;
  },
  body: stubEl(),
};
global.window = stubEl();
const localStore = new Map();
global.window.localStorage = {
  getItem: (k) => (localStore.has(k) ? localStore.get(k) : null),
  setItem: (k, v) => localStore.set(k, String(v)),
  removeItem: (k) => localStore.delete(k),
  clear: () => localStore.clear(),
};
// 日志导出的 blob 下载链路（URL.createObjectURL + a[download]）
const createdUrls = [];
global.URL.createObjectURL = (blob) => { createdUrls.push(blob); return `blob:fake-${createdUrls.length}`; };
global.URL.revokeObjectURL = () => {};
global.createdUrls = createdUrls;

// 定时器：unref 避免挡住进程退出；记录句柄开关状态供停表断言
let openIntervals = 0;
const realSetInterval = global.setInterval;
global.setInterval = (fn, ms, ...a) => {
  const h = realSetInterval(fn, ms, ...a);
  h.unref && h.unref();
  h._open = true;
  openIntervals += 1;
  return h;
};
const realClearInterval = global.clearInterval;
global.clearInterval = (h) => {
  if (h && h._open) { h._open = false; openIntervals -= 1; }
  return realClearInterval(h);
};
const realSetTimeout = global.setTimeout;
global.setTimeout = (fn, ms, ...a) => {
  const h = realSetTimeout(fn, ms, ...a);
  h.unref && h.unref();
  return h;
};

/* ------------------------------------------------ fetch 桩（可编排队列）---- */
const defaults = new Map([
  ["/app/fnmusic-ext/api/config", { values: {} }],
  ["/app/fnmusic-ext/api/status", { version: "t", current_provider: "none", processes: {}, services: {}, lx_source: null }],
  ["/app/fnmusic-ext/api/platforms", { ok: true, enabled: [], registered: [] }],
]);
let routes = new Map(); // path -> bodies 队列（Error 表示 HTTP 非 2xx）
const fetchCalls = [];  // 断言用：{path, method, body}
global.fetchCalls = fetchCalls;

function enqueue(p, ...bodies) {
  if (!routes.has(p)) routes.set(p, []);
  routes.get(p).push(...bodies);
}

global.fetch = async (url, options = {}) => {
  const p = String(url).split("?")[0];
  // 记录完整 URL（含 query）：公共歌单搜索等用例需要断言查询参数契约
  fetchCalls.push({ path: p, url: String(url), method: (options.method || "GET").toUpperCase(), body: options.body });
  if (routes.has(p) && routes.get(p).length) {
    const body = routes.get(p).shift();
    if (body && body.__rawResponse) { return body.resp; }
    if (body instanceof Error) {
      return { ok: false, status: 502, json: async () => ({ detail: body.message }) };
    }
    return { ok: true, status: 200, json: async () => body };
  }
  return { ok: true, status: 200, json: async () => (defaults.get(p) || { ok: true }) };
};

function reset() {
  els.forEach((el) => el._resetState && el._resetState());
  routes = new Map();
  fetchCalls.length = 0;
  global.helpTemplates = [];
  localStore.clear();
  try {
    vm.runInThisContext(`
      updatePrepareSeq++;
      selfUpdatePollSeq++;
      selfUpdateOperationSeq++;
      if (selfUpdatePollTimer) clearTimeout(selfUpdatePollTimer);
      selfUpdatePollTimer = null;
      updateTargetSnapshot = null;
      selfUpdateJobId = null;
      selfUpdateSubmitting = false;
      selfUpdateUncertain = false;
      $("#update-modal").hidden = true;
      if (typeof abortActivePublicDetailRequests !== 'undefined') {
      publicSelectionDetailSeq++;
      abortActivePublicDetailRequests();
      publicSelection = [];
      publicSelectionMap = {};
      publicUserChanges.clear();
      publicUserGuid = "";
      publicUsers = [];
      publicUsersReady = false;
      publicSyncAll = false;
      publicSharedSelection = [];
      publicSharedChanged = false;
      publicDetailRunTarget = "";
      publicProcessSnapshot = null;
      publicReorderSession = null;
      publicReorderSuppressClick = false;
      $("#public-playlists-enabled").checked = true;
    }`);
  } catch (_) {}
}

const tick = (ms) => new Promise((r) => realSetTimeout(r, ms));

function replaceNavigator(value) {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {
    value, configurable: true, writable: true,
    enumerable: descriptor ? descriptor.enumerable : false,
  });
  return () => Object.defineProperty(globalThis, "navigator", descriptor || {
    value: undefined, configurable: true, writable: true,
  });
}

/* ------------------------------------------------ 加载 app.js -------------- */
const src = fs.readFileSync(path.join(__dirname, "static", "app.js"), "utf8");
vm.runInThisContext(src, { filename: "app.js" });

for (const fn of ["pollQr", "checkQrStatus", "startQrLogin", "syncNeteaseAccount", "stopQrPolling"]) {
  assert.strictEqual(typeof global[fn], "function", `app.js 应在全局暴露 ${fn}`);
}

/* ------------------------------------------------ 用例 --------------------- */
const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("checkQrStatus：信封 data.code 各状态分支文案", async () => {
  const cases = [
    [801, "等待扫码…"],
    [802, "已扫码，请在手机上确认"],
    [800, "二维码已过期，请重新生成"],
  ];
  for (const [code, text] of cases) {
    reset();
    enqueue("/app/fnmusic-ext/api/netease/auth/login/check", { ok: true, data: { code, message: "x" } });
    await global.checkQrStatus("K1");
    assert.strictEqual(els.get("#qr-status").textContent, text);
  }
});

test("checkQrStatus：803 信封 → 登录成功并同步账号昵称", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/login/check", { ok: true, data: { code: 803, cookie: "c" } });
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: true, nickname: "小明", user_id: 1 } });
  await global.checkQrStatus("K1");
  await tick(5); // 等 syncNeteaseAccount 的异步 fetch 落定
  assert.ok(els.get("#qr-status").textContent.includes("登录成功"));
  assert.strictEqual(els.get("#qr-check").textContent, "当前登录：小明");
});

test("checkQrStatus：803 扁平 {code} 结构兼容", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/login/check", { code: 803 });
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: true, user_id: 42 } });
  await global.checkQrStatus("K1");
  await tick(5);
  assert.ok(els.get("#qr-status").textContent.includes("登录成功"));
  assert.strictEqual(els.get("#qr-check").textContent, "当前登录：42"); // 无昵称回退 user_id
});

test("checkQrStatus：803 停止轮询定时器", async () => {
  reset();
  const before = openIntervals;
  global.pollQr("K1"); // 默认 2000ms，测试期内不会自然触发
  assert.strictEqual(openIntervals, before + 1);
  enqueue("/app/fnmusic-ext/api/netease/auth/login/check", { ok: true, data: { code: 803 } });
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: false } });
  await global.checkQrStatus("K1");
  await tick(5);
  assert.strictEqual(openIntervals, before); // 803 后停表
});

test("startQrLogin：信封 data.unikey 出码并启动轮询", async () => {
  reset();
  const before = openIntervals;
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: false } });
  enqueue("/app/fnmusic-ext/api/netease/auth/login", { ok: true, data: { unikey: "KEY9", qr_url: "u" } });
  await global.startQrLogin();
  assert.strictEqual(els.get("#qr-img").src, "/app/fnmusic-ext/api/netease/qr?unikey=KEY9");
  assert.strictEqual(els.get("#qr-img").hidden, false);
  assert.strictEqual(els.get("#qr-status").textContent, "请用手机网易云音乐 App 扫码");
  assert.strictEqual(openIntervals, before + 1); // 轮询已启动
  global.stopQrPolling();
});

test("startQrLogin：上游不可达 → 生成失败文案", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/login", new Error("musicbox 服务不可达"), new Error("musicbox 服务不可达"));
  await global.startQrLogin();
  assert.ok(els.get("#qr-status").textContent.startsWith("生成失败："));
  assert.strictEqual(els.get("#qr-img").hidden, true);
});

test("syncNeteaseAccount：未登录清空 / 请求失败清空", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: false } });
  await global.syncNeteaseAccount();
  assert.strictEqual(els.get("#qr-check").textContent, "");
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/status", new Error("down"));
  await global.syncNeteaseAccount();
  assert.strictEqual(els.get("#qr-check").textContent, "");
});

test("大模型：接口完整也默认不勾选，隐藏参数保留缺省值", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LLM_BASE_URL: "https://example.test/v1", FNMUSIC_LLM_API_KEY: "secret",
  } });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-liked").checked, false);
  assert.strictEqual(els.get("#llm-daily").checked, false);
  assert.strictEqual(els.get("#llm-liked-settings").hidden, true);
  assert.strictEqual(els.get("#llm-api-warning").hidden, true);
  assert.strictEqual(els.get("#liked-refresh-hours").value, "0.5");
  assert.strictEqual(els.get("#liked-size").value, "20");
  const values = global.collectConfig();
  assert.strictEqual(values.FNMUSIC_LLM_LIKED_ENABLED, false);
  assert.strictEqual(values.FNMUSIC_LLM_DAILY_ENABLED, false);
  assert.ok(!("FNMUSIC_LIKED_SIZE" in values));
});

test("大模型：已存空白参数不在回填时静默恢复默认", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LLM_LIKED_ENABLED: "true", FNMUSIC_LIKED_SIZE: "", FNMUSIC_LIKED_REFRESH_HOURS: "",
  } });
  await global.loadConfig();
  assert.strictEqual(els.get("#liked-size").value, "");
  assert.strictEqual(els.get("#liked-refresh-hours").value, "");
  assert.throws(() => global.collectConfig(), /必须是/);
});

test("大模型：取消猜你喜欢隐藏但不清空，保存不覆盖已存参数", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LLM_LIKED_ENABLED: "true", FNMUSIC_LIKED_SIZE: "0", FNMUSIC_LIKED_REFRESH_HOURS: "100000.25",
  } });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-liked-settings").hidden, false);
  assert.strictEqual(global.collectConfig().FNMUSIC_LIKED_SIZE, 0);
  assert.strictEqual(global.collectConfig().FNMUSIC_LIKED_REFRESH_HOURS, 100000.25);
  els.get("#llm-liked").checked = false;
  els.get("#llm-liked").dispatch("change");
  assert.strictEqual(els.get("#llm-liked-settings").hidden, true);
  assert.strictEqual(els.get("#liked-size").value, "0");
  assert.strictEqual(els.get("#liked-refresh-hours").value, "100000.25");
  els.get("#liked-size").value = "";
  els.get("#liked-refresh-hours").value = "invalid";
  const values = global.collectConfig();
  assert.ok(!("FNMUSIC_LIKED_SIZE" in values));
  assert.ok(!("FNMUSIC_LIKED_REFRESH_HOURS" in values));
  await global.saveConfig();
  const saved = JSON.parse(fetchCalls.find((c) => c.method === "PUT").body).values;
  assert.strictEqual(saved.FNMUSIC_LLM_LIKED_ENABLED, false);
  assert.ok(!("FNMUSIC_LIKED_SIZE" in saved));
  assert.ok(!("FNMUSIC_LIKED_REFRESH_HOURS" in saved));
});

test("大模型：任一用途显式勾选且接口不完整才警告，输入即时更新", async () => {
  for (const flag of ["#llm-liked", "#llm-daily"]) {
    reset();
    await global.loadConfig();
    els.get(flag).checked = true;
    els.get(flag).dispatch("change");
    assert.strictEqual(els.get("#llm-api-warning").hidden, false);
    assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
    els.get("#llm-base").value = "https://example.test/v1";
    els.get("#llm-base").dispatch("input");
    assert.strictEqual(els.get("#llm-api-warning").hidden, false);
    els.get("#llm-key").value = "secret";
    els.get("#llm-key").dispatch("input");
    assert.strictEqual(els.get("#llm-api-warning").hidden, true);
    els.get("#llm-base").value = "  ";
    els.get("#llm-base").dispatch("input");
    assert.strictEqual(els.get("#llm-api-warning").hidden, false);
    els.get(flag).checked = false;
    els.get(flag).dispatch("change");
    assert.strictEqual(els.get("#llm-api-warning").hidden, true);
  }
});

test("猜你喜欢：有限小时无上限，整数数量端点与小数小时完整提交", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_LLM_LIKED_ENABLED: "true" } });
  await global.loadConfig();
  for (const hours of ["0.5", "0.51", "1.75", "100000.25", "1e100"]) {
    for (const size of ["0", "20", "100"]) {
      els.get("#liked-refresh-hours").value = hours;
      els.get("#liked-size").value = size;
      const values = global.collectConfig();
      assert.strictEqual(values.FNMUSIC_LIKED_REFRESH_HOURS, Number(hours));
      assert.strictEqual(values.FNMUSIC_LIKED_SIZE, Number(size));
    }
  }
});

test("猜你喜欢：无效编辑不截断、不静默恢复默认、不发 PUT", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_LLM_LIKED_ENABLED: "true" } });
  await global.loadConfig();
  for (const [selector, badValues] of [
    ["#liked-size", ["", " ", "20.9", "20junk", "-1", "101", "NaN", "Infinity"]],
    ["#liked-refresh-hours", ["", " ", "0", "0.49", "-1", "0.5junk", "NaN", "Infinity", "1e9999"]],
  ]) {
    for (const bad of badValues) {
      els.get("#liked-size").value = "20";
      els.get("#liked-refresh-hours").value = "0.5";
      els.get(selector).value = bad;
      assert.throws(() => global.collectConfig(), /必须是/);
      await global.saveConfig();
      assert.ok(els.get("#toast").textContent.includes("必须是"));
      assert.strictEqual(fetchCalls.some((c) => c.method === "PUT"), false);
    }
  }
});

test("猜你喜欢参数输入标脏，每日用途不影响每日总开关", async () => {
  reset();
  await global.loadConfig();
  for (const selector of ["#liked-size", "#liked-refresh-hours"]) {
    global.clearDirty();
    els.get(selector).dispatch("input");
    assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
  }
  els.get("#recommend-daily").checked = true;
  els.get("#llm-daily").checked = false;
  assert.strictEqual(global.collectConfig().FNMUSIC_RECOMMEND_DAILY, true);
  els.get("#llm-daily").checked = true;
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_DAILY_ENABLED, true);
  els.get("#recommend-daily").checked = false;
  assert.strictEqual(global.collectConfig().FNMUSIC_RECOMMEND_DAILY, false);
});

const PROMPT_TEMPLATES = { liked: "默认·猜你喜欢 {target} 首", daily: "默认·每日推荐 {count} 首" };
const PROMPT_SCHEMA = {
  FNMUSIC_LLM_LIKED_PROMPT_ENABLED: {}, FNMUSIC_LLM_LIKED_PROMPT: {},
  FNMUSIC_LLM_DAILY_PROMPT_ENABLED: {}, FNMUSIC_LLM_DAILY_PROMPT: {},
};

test("自定义提示词：没存过时预填默认模板，存过的显示最后一次编辑", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/llm/prompt-templates", { ok: true, templates: PROMPT_TEMPLATES });
  await global.loadLlmPromptTemplates();
  assert.strictEqual(vm.runInThisContext("llmPromptTemplates.liked"), PROMPT_TEMPLATES.liked);
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: PROMPT_SCHEMA });
  await global.loadConfig();
  // 没勾选、没存过：文本框收起，内容已经是默认模板
  assert.strictEqual(els.get("#llm-liked-prompt-on").checked, false);
  assert.strictEqual(els.get("#llm-daily-prompt-on").checked, false);
  assert.strictEqual(els.get("#llm-liked-prompt-editor").hidden, true);
  assert.strictEqual(els.get("#llm-daily-prompt-editor").hidden, true);
  assert.strictEqual(els.get("#llm-liked-prompt").value, PROMPT_TEMPLATES.liked);
  assert.strictEqual(els.get("#llm-daily-prompt").value, PROMPT_TEMPLATES.daily);
  // 与默认模板一字不差时存空：以后默认模板升级，没改过的用户自动用新的
  let values = global.collectConfig();
  assert.strictEqual(values.FNMUSIC_LLM_LIKED_PROMPT, "");
  assert.strictEqual(values.FNMUSIC_LLM_LIKED_PROMPT_ENABLED, false);
  // 勾选后文本框出现；取消勾选只收起不清空，再勾选接着上次编辑
  els.get("#llm-liked-prompt-on").checked = true;
  await els.get("#llm-liked-prompt-on").dispatch("change");
  assert.strictEqual(els.get("#llm-liked-prompt-editor").hidden, false);
  assert.strictEqual(els.get("#llm-daily-prompt-editor").hidden, true);
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
  global.clearDirty();
  els.get("#llm-liked-prompt").value = "只推老歌 {target} 首\n多来点粤语歌";
  await els.get("#llm-liked-prompt").dispatch("input");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_LIKED_PROMPT, "只推老歌 {target} 首\n多来点粤语歌");
  els.get("#llm-liked-prompt-on").checked = false;
  await els.get("#llm-liked-prompt-on").dispatch("change");
  assert.strictEqual(els.get("#llm-liked-prompt-editor").hidden, true);
  assert.strictEqual(els.get("#llm-liked-prompt").value, "只推老歌 {target} 首\n多来点粤语歌");
  // 保存：开关与文本一起提交，文本原样多行
  await global.saveConfig();
  const saved = JSON.parse(fetchCalls.filter((c) => c.method === "PUT").pop().body).values;
  assert.strictEqual(saved.FNMUSIC_LLM_LIKED_PROMPT_ENABLED, false);
  assert.strictEqual(saved.FNMUSIC_LLM_LIKED_PROMPT, "只推老歌 {target} 首\n多来点粤语歌");
  assert.strictEqual(saved.FNMUSIC_LLM_DAILY_PROMPT, "");
  // 重新加载：存过的显示最后一次编辑而不是默认模板
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LLM_LIKED_PROMPT_ENABLED: "false", FNMUSIC_LLM_LIKED_PROMPT: "只推老歌 {target} 首\n多来点粤语歌",
  }, schema: PROMPT_SCHEMA });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-liked-prompt").value, "只推老歌 {target} 首\n多来点粤语歌");
  assert.strictEqual(els.get("#llm-liked-prompt-editor").hidden, true);
  // 恢复默认模板：内容回到默认，提交时存空
  await els.get("#llm-liked-prompt-reset").dispatch("click");
  assert.strictEqual(els.get("#llm-liked-prompt").value, PROMPT_TEMPLATES.liked);
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_LIKED_PROMPT, "");
});

test("自定义提示词：模板接口失败不影响使用，旧后端没有这两项时不提交", async () => {
  reset();
  // 模板接口失败：保留上一次拿到的默认模板，文本框照常可编辑
  enqueue("/app/fnmusic-ext/api/llm/prompt-templates", new Error("down"));
  const templates = await global.loadLlmPromptTemplates();
  assert.deepStrictEqual(templates, PROMPT_TEMPLATES);
  vm.runInThisContext('llmPromptTemplates = { liked: "", daily: "" };');  // 从没拿到过默认模板
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LLM_DAILY_PROMPT_ENABLED: "true", FNMUSIC_LLM_DAILY_PROMPT: "多来点老歌 {count} 首",
  }, schema: PROMPT_SCHEMA });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-daily-prompt-editor").hidden, false);
  assert.strictEqual(els.get("#llm-daily-prompt").value, "多来点老歌 {count} 首");
  await els.get("#llm-daily-prompt-reset").dispatch("click");  // 默认模板没拿到：不动已有内容
  assert.strictEqual(els.get("#llm-daily-prompt").value, "多来点老歌 {count} 首");
  assert.ok(els.get("#toast").textContent.includes("刷新页面"));
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: { FNMUSIC_LLM_BASE_URL: {} } });
  await global.loadConfig();
  const values = global.collectConfig();
  assert.ok(!("FNMUSIC_LLM_LIKED_PROMPT" in values) && !("FNMUSIC_LLM_LIKED_PROMPT_ENABLED" in values));
  assert.ok(!("FNMUSIC_LLM_DAILY_PROMPT" in values) && !("FNMUSIC_LLM_DAILY_PROMPT_ENABLED" in values));
});

test("自定义提示词：卡片在用量统计上方，开关、文本框、恢复默认按钮齐全", () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const card = html.indexOf('<div class="card" id="llm-prompt-card">');
  assert.ok(card > 0 && card < html.indexOf('<div class="card" id="llm-usage-card">'));
  for (const el of ["llm-liked-prompt-on", "llm-liked-prompt", "llm-liked-prompt-reset",
                    "llm-daily-prompt-on", "llm-daily-prompt", "llm-daily-prompt-reset"]) {
    assert.ok(html.includes(`id="${el}"`), el);
  }
  assert.ok(html.includes('id="llm-liked-prompt-editor" hidden'));
  assert.ok(html.includes('id="llm-daily-prompt-editor" hidden'));
  assert.ok(/<textarea class="input" id="llm-liked-prompt"[^>]*maxlength="6000"/.test(html));
  assert.ok(/<textarea class="input" id="llm-daily-prompt"[^>]*maxlength="6000"/.test(html));
  const css = fs.readFileSync(path.join(__dirname, "static", "style.css"), "utf8");
  assert.ok(css.includes("textarea.input"));
  assert.ok(/\.llm-prompt-editor\[hidden\][^}]*\{ display: none; \}/.test(css));
});

test("大模型页面：无最大小时限制、初始隐藏且语义说明完整", () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const hours = html.match(/<input[^>]*id="liked-refresh-hours"[^>]*>/)[0];
  assert.ok(!/\bmax=/.test(hours));
  assert.ok(hours.includes('step="any"'));
  assert.ok(html.includes('id="llm-liked-settings" hidden'));
  assert.ok(html.includes('id="llm-api-warning" role="status" hidden'));
  for (const phrase of ["不会自动启用", "首次被客户端获取", "停止生成且不展示猜你喜欢",
                        "优先从本地曲库挑", "不再使用网易云自带的每日推荐"]) {
    assert.ok(html.includes(phrase), phrase);
  }
});

test("markDirty / clearDirty：save-bar 的 show 类显隐与文案同步", () => {
  reset();
  global.markDirty("已修改配置");
  assert.strictEqual(els.get("#save-note").textContent, "已修改配置");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
  global.clearDirty();
  assert.strictEqual(els.get("#save-note").textContent, "");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
});

test("lxUploadScript→lxAfterUpload：上传成功后 file:// URL 填入输入框（上传本身不改配置不标脏）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/lx/upload", {
    ok: true,
    data: { path: "/data/lxmusic/uploads/mine.js", url: "file:///data/lxmusic/uploads/mine.js", meta: { name: "上传源" } },
  });
  const r = await global.lxUploadScript("mine.js", "/*stub*/");
  assert.strictEqual(r.data.url, "file:///data/lxmusic/uploads/mine.js");
  await global.lxAfterUpload(r);
  assert.strictEqual(els.get("#lx-url").value, "file:///data/lxmusic/uploads/mine.js");
  assert.strictEqual(els.get("#lx-upload-note").textContent, "已上传：上传源");
  // 添加进列表后才标脏（桩元素常驻以保留加载期监听器绑定，改查 save-bar 的 show 类）
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
});

test("lxAfterUpload：同名源被就地更新且已在列表并启用 → 提示已生效、刷新运行状态、不标脏（issue #158）", async () => {
  reset();
  const url = "file:///data/lxserver/users/source/_open/音源.js";
  // 已保存过的列表项带稳定 id（否则状态轮询会补 id 并标脏，与本次改动无关）
  vm.runInThisContext(`lxSourceList = [{ id: "音源.js", name: "音源", url: "${url}", active: true }]; lxSourceListDirty = false;`);
  enqueue("/app/fnmusic-ext/api/lx/upload", {
    ok: true,
    data: { url, meta: { name: "音源", version: "1.1.0" }, replaced: true, previous_version: "1.0.0", running: true },
  });
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t", current_provider: "none", processes: {}, services: {},
    lx_source: { state: "ready", sources: [{ id: "音源.js", name: "音源", version: "1.1.0", status: "success", url }] },
  });
  const r = await global.lxUploadScript("音源1.1 .js", "/*stub*/");
  await global.lxAfterUpload(r);
  await tick(0);
  assert.strictEqual(els.get("#lx-url").value, url);
  assert.strictEqual(els.get("#lx-upload-note").textContent, "已替换同名源：音源（v1.0.0 → v1.1.0），新版本已生效");
  // 立即刷新运行快照，概览里的版本号才会跟着变
  assert.ok(fetchCalls.some((c) => c.path === "/app/fnmusic-ext/api/status"), "应立即刷新运行状态");
  assert.strictEqual(vm.runInThisContext("lxRuntimeSnapshot.sources[0].version"), "1.1.0");
  // URL 与启用态都没变，配置不需要保存
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
  assert.strictEqual(vm.runInThisContext("lxSourceListDirty"), false);
  vm.runInThisContext("lxSourceList = []; lxRuntimeSnapshot = null;");
});

test("lxAfterUpload：同名源被就地更新但不在列表 → 提示先添加再保存启用，不标脏", async () => {
  reset();
  const url = "file:///data/lxserver/users/source/_open/音源.js";
  vm.runInThisContext("lxSourceList = []; lxSourceListDirty = false;");
  enqueue("/app/fnmusic-ext/api/lx/upload", {
    ok: true,
    data: { url, meta: { name: "音源", version: "2.0.0" }, replaced: true, previous_version: "" },
  });
  const r = await global.lxUploadScript("音源.js", "/*stub*/");
  await global.lxAfterUpload(r);
  await tick(0);
  assert.strictEqual(els.get("#lx-url").value, url);
  assert.strictEqual(els.get("#lx-upload-note").textContent, "已替换同名源：音源（旧版本 → v2.0.0），请点「添加」加入列表后保存启用");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
  assert.strictEqual(vm.runInThisContext("lxSourceListDirty"), false);
  assert.strictEqual(vm.runInThisContext("lxSourceList.length"), 0);
});

test("lxAfterUpload：同名源被就地更新、列表里勾了激活但后台未启用 → 提示保存后启用，不误报已生效（issue #158）", async () => {
  reset();
  const url = "file:///data/lxserver/users/source/_open/音源.js";
  // 面板里刚点开「激活」还没保存：后台该源仍是停用状态，替换后不会自动运行
  vm.runInThisContext(`lxSourceList = [{ id: "音源.js", name: "音源", url: "${url}", active: true }]; lxSourceListDirty = false;`);
  enqueue("/app/fnmusic-ext/api/lx/upload", {
    ok: true,
    data: { url, meta: { name: "音源", version: "1.1.0" }, replaced: true, previous_version: "1.0.0", running: false },
  });
  const r = await global.lxUploadScript("音源1.1 .js", "/*stub*/");
  await global.lxAfterUpload(r);
  await tick(0);
  const note = els.get("#lx-upload-note").textContent;
  assert.ok(note.startsWith("已替换同名源：音源（v1.0.0 → v1.1.0），点「保存」后启用新版本"), note);
  assert.ok(!note.includes("已生效"), note);
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
  vm.runInThisContext("lxSourceList = [];");
});

test("lxAfterUpload：同名源被就地更新、列表里未激活但后台仍在运行 → 提示保存会停用（issue #158）", async () => {
  reset();
  const url = "file:///data/lxserver/users/source/_open/音源.js";
  vm.runInThisContext(`lxSourceList = [{ id: "音源.js", name: "音源", url: "${url}", active: false }]; lxSourceListDirty = false;`);
  enqueue("/app/fnmusic-ext/api/lx/upload", {
    ok: true,
    data: { url, meta: { name: "音源", version: "1.1.0" }, replaced: true, previous_version: "1.0.0", running: true },
  });
  const r = await global.lxUploadScript("音源1.1 .js", "/*stub*/");
  await global.lxAfterUpload(r);
  await tick(0);
  const note = els.get("#lx-upload-note").textContent;
  assert.ok(note.includes("新版本已在后台生效"), note);
  assert.ok(note.includes("点「激活」再保存"), note);
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
  vm.runInThisContext("lxSourceList = [];");
});

test("lxAfterUpload：同名源被就地更新且后台在运行、但已从面板列表移除 → 提示重新添加否则保存会停用（issue #158）", async () => {
  reset();
  const url = "file:///data/lxserver/users/source/_open/音源.js";
  vm.runInThisContext("lxSourceList = []; lxSourceListDirty = false;");
  enqueue("/app/fnmusic-ext/api/lx/upload", {
    ok: true,
    data: { url, meta: { name: "音源", version: "1.1.0" }, replaced: true, previous_version: "1.0.0", running: true },
  });
  const r = await global.lxUploadScript("音源1.1 .js", "/*stub*/");
  await global.lxAfterUpload(r);
  await tick(0);
  const note = els.get("#lx-upload-note").textContent;
  assert.ok(note.includes("不在当前列表里"), note);
  assert.ok(note.includes("点「添加」重新加入"), note);
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
  assert.strictEqual(vm.runInThisContext("lxSourceListDirty"), false);
});

test("洛雪源列表：旧数据（无 active 标记）按 LX_SOURCE_URL 推导激活态", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: {
      LX_SOURCE_URL: "file:///a.js",
      LX_SOURCE_LIST: '[{"name":"甲","url":"file:///a.js"},{"name":"乙","url":"file:///b.js"}]',
    },
  });
  await global.loadConfig();
  const html = els.get("#lx-source-list").innerHTML;
  assert.ok(html.includes("已配置启用"), "匹配 LX_SOURCE_URL 只代表已配置启用，而非运行就绪");
  assert.ok(html.includes("运行状态未知"));
  assert.ok(html.includes("取消激活"), "激活项应有取消激活按钮");
  assert.ok(html.includes("激活"), "未激活项应有激活按钮");
  // 恰好一处已激活
  assert.strictEqual((html.match(/lx-badge/g) || []).length, 1);
});

test("洛雪源列表：多源同时激活共存渲染", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: {
      LX_SOURCE_LIST: JSON.stringify([
        { name: "甲", url: "file:///a.js", active: true },
        { name: "乙", url: "file:///b.js", active: true },
        { name: "丙", url: "file:///c.js", active: false },
      ]),
    },
  });
  await global.loadConfig();
  const html = els.get("#lx-source-list").innerHTML;
  assert.strictEqual((html.match(/lx-badge/g) || []).length, 2, "两个已激活徽标");
  assert.strictEqual((html.match(/lx-btn-deactivate/g) || []).length, 2, "两个取消激活按钮");
  assert.strictEqual((html.match(/lx-btn-activate/g) || []).length, 1, "一个激活按钮");
});

test("洛雪源列表：轮询只同步运行徽标，不覆盖待保存激活与取消", async () => {
  reset();
  const items = [{ name: "甲", url: "file:///a.js", active: true },
    { name: "乙", url: "file:///b.js", active: false }];
  enqueue("/app/fnmusic-ext/api/config", { values: { LX_SOURCE_LIST: JSON.stringify(items) } });
  await global.loadConfig();
  global.deactivateLxSource(0);
  global.activateLxSource(1);
  const sourceStatus = (sources) => ({ version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: { state: "degraded", sources } });
  enqueue("/app/fnmusic-ext/api/status", sourceStatus([
    { url: "file:///a.js", status: "success" },
    { url: "file:///b.js", status: "failed", error: '<img src=x onerror="bad">' },
  ]));
  await global.loadStatus();
  let html = els.get("#lx-source-list").innerHTML;
  assert.ok(html.includes("待保存取消"));
  assert.ok(html.includes("待保存激活"));
  assert.ok(html.includes("运行就绪"));
  assert.ok(html.includes("运行失败"));
  assert.ok(html.includes("&lt;img"));
  assert.ok(!html.includes("<img src=x"));
  assert.ok(els.get("#save-bar").classList.contains("show"));
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
    ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try {
    assert.deepStrictEqual(JSON.parse(global.collectConfig().LX_SOURCE_LIST).map((s) => s.active), [false, true]);
  } finally { global.document.querySelectorAll = qsa; }
  enqueue("/app/fnmusic-ext/api/status", sourceStatus([{ url: "file:///b.js", initialized: true }]));
  await global.loadStatus();
  html = els.get("#lx-source-list").innerHTML;
  assert.ok(!html.includes("运行就绪"), "缺少 status 不可用 initialized=true 假报成功");
  assert.ok(html.includes("运行状态未知"));
  assert.ok(html.includes("待保存激活"));
  const ovHtml = els.get("#ov-lx").innerHTML;
  assert.ok(ovHtml.includes("就绪 0 · 失败 0 · 待定 1"), "escapeHtml(0) 不得把数字 0 抹空");
});

test("洛雪源列表：状态刷新失败撤掉旧就绪徽标，但保留待保存编辑", async () => {
  reset();
  const items = [
    { name: "甲", url: "file:///a.js", active: true },
    { name: "乙", url: "file:///b.js", active: false },
    { name: "丙", url: "file:///c.js", active: false },
  ];
  enqueue("/app/fnmusic-ext/api/config", { values: { LX_SOURCE_LIST: JSON.stringify(items) } });
  await global.loadConfig();
  global.deactivateLxSource(0);
  global.activateLxSource(1);
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: { state: "ready", sources: [{ url: "file:///a.js", status: "success" }] },
  });
  await global.loadStatus();
  assert.ok(els.get("#lx-source-list").innerHTML.includes("运行就绪"));
  const draft = vm.runInThisContext("JSON.stringify(lxSourceList)");
  const note = els.get("#save-note").textContent;
  enqueue("/app/fnmusic-ext/api/status", new Error("服务暂不可用"));
  await global.loadStatus();
  const html = els.get("#lx-source-list").innerHTML;
  assert.ok(!html.includes("运行就绪"));
  assert.ok(!html.includes('dot ok'));
  assert.ok(html.includes("待保存取消"));
  assert.ok(html.includes("待保存激活"));
  assert.ok(!html.includes("未运行"), "快照获取失败不能按配置推断未运行");
  assert.strictEqual((html.match(/运行状态未知/g) || []).length, items.length);
  assert.strictEqual(vm.runInThisContext("lxRuntimeSnapshot"), null);
  assert.strictEqual(vm.runInThisContext("JSON.stringify(lxSourceList)"), draft);
  assert.strictEqual(vm.runInThisContext("dirty && lxSourceListDirty"), true);
  assert.ok(els.get("#save-bar").classList.contains("show"));
  assert.strictEqual(els.get("#save-note").textContent, note);
});

test("洛雪源列表：空运行快照下已启用与未启用源均显示未知", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { LX_SOURCE_LIST: JSON.stringify([
    { name: "甲", url: "file:///a.js", active: true },
    { name: "乙", url: "file:///b.js", active: false },
  ]) } });
  await global.loadConfig();
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t", current_provider: "lxmusic", processes: {}, services: {}, lx_source: null,
  });
  await global.loadStatus();
  const html = els.get("#lx-source-list").innerHTML;
  assert.strictEqual((html.match(/运行状态未知/g) || []).length, 2);
  assert.ok(!html.includes("未运行"));
  assert.ok(!html.includes('dot ok'));
  assert.strictEqual(vm.runInThisContext("dirty"), false);
});

test("洛雪源列表：本地上传源缺失 sourceUrl 时按 id/文件名兜底匹配运行状态", async () => {
  reset();
  const items = [
    { name: "本地源甲", url: "file:///data/lxserver/users/source/_open/local_a.js", active: true },
    { name: "历史上传源乙", url: "file:///data/lxmusic/uploads/legacy_b.js", active: true },
  ];
  enqueue("/app/fnmusic-ext/api/config", { values: { LX_SOURCE_LIST: JSON.stringify(items) } });
  await global.loadConfig();
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t",
    current_provider: "lxmusic",
    processes: {},
    services: {},
    lx_source: {
      state: "degraded",
      ready_count: 1,
      failed_count: 1,
      pending_count: 0,
      sources: [
        { id: "local_a.js", name: "本地源甲", url: "", status: "success" },
        { id: "legacy_b", name: "历史上传源乙", url: "", status: "failed", error: "脚本语法错误" },
      ],
    },
  });
  await global.loadStatus();
  const html = els.get("#lx-source-list").innerHTML;
  assert.ok(html.includes("运行就绪"), "空 url 的本地上传源应通过 id 匹配运行就绪");
  assert.ok(html.includes("运行失败"), "历史 uploads 路径本地源应通过文件名/名称匹配运行失败");
  assert.ok(html.includes("脚本语法错误"), "本地上传源错误详情应正常渲染");
});

test("collectConfig：lxmusic 下无激活源时拒绝提交", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: { LX_SOURCE_LIST: '[{"name":"甲","url":"file:///a.js","active":false}]' },
  });
  await global.loadConfig();
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) =>
    sel === "input[name=provider]" ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try {
    assert.throws(() => global.collectConfig(), /请至少激活一个洛雪源/);
  } finally {
    global.document.querySelectorAll = qsa;
  }
});

test("collectConfig：有激活源时提交列表且不提交 LX_SOURCE_URL（后端派生）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: {
      LX_SOURCE_LIST: JSON.stringify([
        { name: "甲", url: "file:///a.js", active: true },
        { name: "乙", url: "file:///b.js", active: false },
      ]),
    },
  });
  await global.loadConfig();
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) =>
    sel === "input[name=provider]" ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try {
    const values = global.collectConfig();
    assert.strictEqual(values.LX_SOURCE_URL, undefined);
    assert.deepStrictEqual(JSON.parse(values.LX_SOURCE_LIST), [
      { name: "甲", url: "file:///a.js", active: true },
      { name: "乙", url: "file:///b.js", active: false },
    ]);
  } finally {
    global.document.querySelectorAll = qsa;
  }
});

test("saveConfig：保存失败后刷新成功或失败均保留草稿和 dirty", async () => {
  for (const refreshFails of [false, true]) {
    reset();
    const items = [
      { name: "甲", url: "file:///a.js", active: true, id: "a" },
      { name: "乙", url: "file:///b.js", active: false, id: "b" },
    ];
    enqueue("/app/fnmusic-ext/api/config", { values: {
      FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify(items),
      FNMUSIC_LX_SOURCE_ORDER: '["a","b"]',
    } });
    await global.loadConfig();
    const status = { version: "t", current_provider: "lxmusic",
      processes: { lxmusic: { state: "RUNNING" } }, services: { lxmusic: { reachable: true } },
      lx_source: { state: "ready", sources: [{ url: "file:///a.js", status: "success" }] } };
    enqueue("/app/fnmusic-ext/api/status", status);
    await global.loadStatus();
    global.deactivateLxSource(0);
    global.activateLxSource(1);
    els.get("#lx-url").value = "https://example.com/draft.js";
    const draft = vm.runInThisContext("JSON.stringify([lxSourceList, lxSourceOrder, configValues])");
    const note = els.get("#save-note").textContent;
    enqueue("/app/fnmusic-ext/api/config", new Error("写入失败"));
    enqueue("/app/fnmusic-ext/api/status", refreshFails ? new Error("刷新失败") : status);
    const qsa = global.document.querySelectorAll;
    global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
      ? [{ value: "lxmusic", checked: true }] : qsa(sel);
    try { await global.saveConfig(); await tick(0); } finally { global.document.querySelectorAll = qsa; }
    assert.strictEqual(vm.runInThisContext("JSON.stringify([lxSourceList, lxSourceOrder, configValues])"), draft);
    assert.strictEqual(vm.runInThisContext("dirty && lxSourceListDirty"), true);
    assert.ok(els.get("#save-bar").classList.contains("show"));
    assert.strictEqual(els.get("#save-note").textContent, note);
    assert.strictEqual(els.get("#lx-url").value, "https://example.com/draft.js");
    assert.strictEqual(els.get("#save-btn").disabled, false);
    assert.strictEqual(els.get("#save-btn").textContent, "保存并生效");
    assert.strictEqual(els.get("#toast").className, "toast fail");
    assert.ok(els.get("#toast").textContent.includes("保存失败：写入失败"));
    assert.strictEqual(fetchCalls.filter((c) => c.path.endsWith("/api/config") && c.method === "GET").length, 1,
      "保存失败不能重新加载配置覆盖草稿");
    assert.strictEqual(fetchCalls.filter((c) => c.path.endsWith("/api/config") && c.method === "PUT").length, 1);
    assert.strictEqual(fetchCalls.filter((c) => c.path.endsWith("/api/status")).length, 2);
    const html = els.get("#lx-source-list").innerHTML;
    assert.ok(html.includes("待保存取消"));
    assert.ok(html.includes("待保存激活"));
    if (refreshFails) {
      assert.ok(!html.includes("运行就绪"));
      assert.strictEqual((html.match(/运行状态未知/g) || []).length, items.length);
      for (const sel of ["#ov-processes", "#ov-services", "#ov-lx"]) {
        assert.ok(/未知|获取失败/.test(els.get(sel).innerHTML), sel);
        assert.ok(!els.get(sel).innerHTML.includes('dot ok'), sel);
      }
    } else {
      assert.ok(html.includes("运行就绪"), "刷新成功仍应显示真实运行状态");
    }
  }
});

test("saveConfig：自动取消失效源后提示保存成功并刷新激活状态", async () => {
  reset();
  const items = [
    { name: "失效源", url: "file:///bad.js", active: true },
    { name: "可用源", url: "file:///good.js", active: true },
  ];
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify(items),
  } });
  await global.loadConfig();
  global.markDirty();
  enqueue("/app/fnmusic-ext/api/config", {
    ok: true, changed: ["LX_SOURCE_LIST"],
    actions: [
      { kind: "lx_activate", op: "activate", source: "失效源", ok: false, error: "源错误", auto_disabled: true },
      { kind: "lx_activate", op: "activate", source: "可用源", ok: true },
    ],
    warnings: [{ source: "失效源", url: "file:///bad.js", message: "源错误" }],
  }, { values: {
    FNMUSIC_LX_ENABLED: "true", LX_SOURCE_URL: "file:///good.js",
    LX_SOURCE_LIST: JSON.stringify(items.map((i, index) => ({ ...i, active: index === 1 }))),
  } });
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) =>
    sel === "input[name=provider]" ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try {
    await global.saveConfig();
  } finally {
    global.document.querySelectorAll = qsa;
  }
  const message = els.get("#toast").textContent;
  assert.ok(message.includes("已保存"));
  assert.ok(message.includes("「失效源」失效，无法激活，已自动取消激活（源错误）"));
  assert.strictEqual(els.get("#toast").className, "toast ok");
  assert.strictEqual((els.get("#lx-source-list").innerHTML.match(/lx-badge/g) || []).length, 1);
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
  assert.strictEqual(els.get("#save-btn").disabled, false);
});

test("saveConfig：服务故障的源保留激活并如实提示，不谎报已取消激活", async () => {
  reset();
  const items = [
    { name: "故障源", url: "file:///down.js", active: true },
  ];
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify(items),
  } });
  await global.loadConfig();
  global.markDirty();
  enqueue("/app/fnmusic-ext/api/config", {
    ok: true, changed: ["LX_SOURCE_LIST"],
    actions: [
      { kind: "lx_activate", op: "activate", source: "故障源", ok: false,
        error: "服务未就绪", category: "service_unavailable" },
    ],
    warnings: [{ source: "故障源", url: "file:///down.js", message: "服务未就绪",
                 category: "service_unavailable" }],
  }, { values: {
    FNMUSIC_LX_ENABLED: "true", LX_SOURCE_URL: "file:///down.js",
    LX_SOURCE_LIST: JSON.stringify(items),
  } });
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) =>
    sel === "input[name=provider]" ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try {
    await global.saveConfig();
  } finally {
    global.document.querySelectorAll = qsa;
  }
  const message = els.get("#toast").textContent;
  assert.ok(message.includes("「故障源」服务暂不可用，激活配置已保留（服务未就绪）"));
  assert.ok(!message.includes("已自动取消激活"));
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
});

test("saveConfig：忙与初始化待定保留配置提示，不谎报停用", async () => {
  for (const [category, label] of [["source_operation_busy", "源操作忙碌"], ["initialization_pending", "初始化待定"]]) {
    reset();
    const values = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([
      { name: "源", url: "file:///pending.js", active: true }]) };
    enqueue("/app/fnmusic-ext/api/config", { values });
    await global.loadConfig();
    enqueue("/app/fnmusic-ext/api/config", { ok: true, changed: [],
      actions: [{ kind: "lx_activate", op: "activate", source: "源", ok: false, category, error: "稍后重试" }],
      warnings: [{ source: "源", category, message: "稍后重试" }],
    }, { values });
    const qsa = global.document.querySelectorAll;
    global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
      ? [{ value: "lxmusic", checked: true }] : qsa(sel);
    try { await global.saveConfig(); } finally { global.document.querySelectorAll = qsa; }
    const message = els.get("#toast").textContent;
    assert.ok(message.includes(`${label}，激活配置已保留`));
    assert.ok(!message.includes("已自动取消激活"));
    assert.strictEqual(els.get("#toast").className, "toast fail");
    assert.ok(els.get("#lx-source-list").innerHTML.includes("已配置启用"));
  }
});

test("collectConfig：全部源自动停用后仍可保存其它设置且不恢复旧激活标记", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_LX_ENABLED: "true", LX_SOURCE_URL: "",
    LX_SOURCE_LIST: '[{"name":"失效源","url":"file:///bad.js","active":false}]',
  } });
  await global.loadConfig();
  assert.strictEqual((els.get("#lx-source-list").innerHTML.match(/lx-badge/g) || []).length, 0);
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) =>
    sel === "input[name=provider]" ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try {
    assert.strictEqual(JSON.parse(global.collectConfig().LX_SOURCE_LIST)[0].active, false);
  } finally {
    global.document.querySelectorAll = qsa;
  }
});

/* ---------------- 洛雪源启动失败后自动改为未激活（运行时判定，配置随后同步） */
function lxAutoDisabledStatus(entry, sources = []) {
  return { version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: { state: sources.length ? "ready" : "unconfigured", sources, auto_disabled: [entry] } };
}

function lxMirroredConfig(values, revision, overrides = {}) {
  return { values, revision, lx_auto_disable_guard: "same-non-lx-config",
    presence: Object.fromEntries(Object.keys(values).map((key) => [key, true])), ...overrides };
}

const clearToast = () => {
  const el = els.get("#toast");
  el.textContent = ""; el.className = ""; el.hidden = true;
};

test("洛雪源自动改为未激活：提示一次，合并停用与指针变化，列表显示原因", async () => {
  reset();
  const at = Math.floor(Date.now() / 1000) - 60;
  const slow = { name: "慢源", url: "https://example.com/slow.js", active: true, id: "slow.js" };
  const items = [slow,
    { name: "好源", url: "https://example.com/good.js", active: true, id: "good.js" },
    { name: "闲置源", url: "https://example.com/idle.js", active: false, id: "idle.js" }];
  const before = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify(items), LX_SOURCE_URL: slow.url };
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(before, "rev-1"));
  await global.loadConfig();
  assert.ok(els.get("#lx-source-list").innerHTML.includes("未激活"), "未激活的源显示为「未激活」");
  assert.ok(!els.get("#lx-source-list").innerHTML.includes("未启用"));
  const entry = { id: "slow.js", name: "慢源", url: slow.url, code: "resolve_timeout", at };
  const status = lxAutoDisabledStatus(entry, [
    { id: "good.js", name: "好源", status: "success", url: "https://example.com/good.js" }]);
  // 后端已把慢源在配置里标为未激活
  const mirrored = items.map((item, index) => ({ ...item, active: index === 0 ? false : item.active }));
  const next = lxMirroredConfig({ ...before, LX_SOURCE_LIST: JSON.stringify(mirrored), LX_SOURCE_URL: items[1].url }, "rev-2");
  enqueue("/app/fnmusic-ext/api/status", status);
  enqueue("/app/fnmusic-ext/api/config", next);
  await global.loadStatus();
  assert.strictEqual(els.get("#toast").className, "toast warn");
  assert.strictEqual(els.get("#toast").textContent,
    "洛雪源「慢源」启动时初始化超时，已自动改为未激活，确认脚本可用后可点「激活」");
  let html = els.get("#lx-source-list").innerHTML;
  assert.ok(html.includes("上次启动初始化超时，已自动改为未激活；确认脚本可用后点「激活」重新启用"), html);
  assert.strictEqual((html.match(/lx-badge/g) || []).length, 1, "重载后只有好源是已配置启用");
  assert.strictEqual((html.match(/lx-btn-activate/g) || []).length, 2, "慢源可以重新点「激活」");
  assert.strictEqual(vm.runInThisContext("JSON.stringify(lxSourceList.map((i) => i.active))"), "[false,true,false]");
  assert.strictEqual(vm.runInThisContext("dirty"), false);
  // 同一事件不再重复提示；行内原因继续保留
  clearToast();
  enqueue("/app/fnmusic-ext/api/status", status);
  await global.loadStatus();
  assert.strictEqual(els.get("#toast").textContent, "");
  assert.strictEqual(els.get("#toast").hidden, true);
  assert.ok(els.get("#lx-source-list").innerHTML.includes("上次启动初始化超时"));
  // 新的一次启动失败（发生时间不同）才再次提示
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus({ ...entry, at: at + 1 }, [
    { id: "good.js", name: "好源", status: "success", url: "https://example.com/good.js" }]));
  enqueue("/app/fnmusic-ext/api/config", next);
  await global.loadStatus();
  assert.ok(els.get("#toast").textContent.includes("「慢源」启动时初始化超时"));
});

test("洛雪源自动改为未激活：一天前的旧事件不弹提示，只在列表里说明原因", async () => {
  reset();
  const slow = { name: "慢源", url: "https://example.com/slow.js", active: false, id: "slow.js" };
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([slow]) } });
  await global.loadConfig();
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(
    { id: "slow.js", name: "慢源", url: slow.url, code: "initialization_failed", at: Math.floor(Date.now() / 1000) - 2 * 86400 }));
  await global.loadStatus();
  assert.strictEqual(els.get("#toast").textContent, "");
  const html = els.get("#lx-source-list").innerHTML;
  assert.ok(html.includes("上次启动初始化失败，已自动改为未激活"), html);
});

test("洛雪源自动改为未激活：页面有未保存修改时只合并这一项，保住草稿并跟上配置版本", async () => {
  reset();
  const slow = { name: "慢源", url: "https://example.com/slow.js", active: true, id: "slow.js" };
  const other = { name: "乙", url: "file:///b.js", active: false };
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig({ FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([slow, other]) }, "rev-1"));
  await global.loadConfig();
  global.activateLxSource(1); // 用户自己的修改：激活乙
  els.get("#lx-url").value = "https://example.com/draft.js";
  const note = els.get("#save-note").textContent;
  const mirrored = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([{ ...slow, active: false }, other]) };
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(
    { id: "slow.js", name: "慢源", url: slow.url, code: "resolve_timeout", at: Math.floor(Date.now() / 1000) }));
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(mirrored, "rev-2"));
  await global.loadStatus();
  assert.strictEqual(els.get("#toast").className, "toast warn");
  assert.strictEqual(vm.runInThisContext("JSON.stringify(lxSourceList.map((i) => i.active))"), "[false,true]");
  assert.strictEqual(els.get("#lx-url").value, "https://example.com/draft.js", "输入框里的草稿不能被重载清掉");
  assert.strictEqual(vm.runInThisContext("dirty && lxSourceListDirty"), true);
  assert.strictEqual(els.get("#save-note").textContent, note);
  assert.strictEqual(vm.runInThisContext("currentConfigRevision"), "rev-2");
  const html = els.get("#lx-source-list").innerHTML;
  assert.ok(html.includes("待保存激活"), "用户对乙的修改保留");
  assert.ok(html.includes("上次启动初始化超时"));
  // 下一次保存带的是新版本号，不会被判为配置冲突
  enqueue("/app/fnmusic-ext/api/config", { ok: true, changed: ["LX_SOURCE_LIST"], actions: [], warnings: [] }, { values: mirrored });
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
    ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try { await global.saveConfig(); } finally { global.document.querySelectorAll = qsa; }
  const put = fetchCalls.filter((c) => c.path.endsWith("/api/config") && c.method === "PUT").pop();
  assert.strictEqual(JSON.parse(put.body).base_revision, "rev-2");
  assert.deepStrictEqual(JSON.parse(JSON.parse(put.body).values.LX_SOURCE_LIST).map((i) => i.active), [false, true]);
});

test("洛雪源自动改为未激活：混有其他变更时不合并，保留原版本用于 409", async () => {
  const slow = { name: "慢源", url: "https://example.com/slow.js", active: true, id: "slow.js" };
  const good = { name: "好源", url: "https://example.com/good.js", active: true, id: "good.js" };
  const idle = { name: "闲置源", url: "https://example.com/idle.js", active: false, id: "idle.js" };
  const before = { FNMUSIC_LX_ENABLED: "true", LX_URL_TIMEOUT: "15.0", LX_SOURCE_LIST: JSON.stringify([slow, good, idle]), LX_SOURCE_URL: slow.url };
  const off = { ...slow, active: false };
  const mirrored = { ...before, LX_SOURCE_LIST: JSON.stringify([off, good, idle]), LX_SOURCE_URL: good.url };
  const variants = [
    ["额外设置", { ...mirrored, FNMUSIC_LX_URL_TIMEOUT: "30" }],
    ["删除设置", Object.fromEntries(Object.entries(mirrored).filter(([k]) => k !== "LX_URL_TIMEOUT"))],
    ["不可见设置", mirrored, { lx_auto_disable_guard: "different-non-lx-config" }],
    ["旧后端不能证明无其他变化", mirrored, { lx_auto_disable_guard: undefined }],
    ["补丁未发生", before],
    ["指针保持指向停用项", { ...mirrored, LX_SOURCE_URL: slow.url }],
    ["指针指向非激活项", { ...mirrored, LX_SOURCE_URL: idle.url }],
    ["重排", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([good, off, idle]) }],
    ["新增", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([off, good, idle, { url: "file:///new.js", active: false }]) }],
    ["删除", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([off, good]) }],
    ["改名", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([{ ...off, name: "已改名" }, good, idle]) }],
    ["换脚本", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([{ ...off, url: "file:///new.js" }, good, idle]) }],
    ["换 ID", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([{ ...off, id: "new.js" }, good, idle]) }],
    ["未标记的源停用", { ...mirrored, LX_SOURCE_URL: "", LX_SOURCE_LIST: JSON.stringify([off, { ...good, active: false }, idle]) }],
    ["原本非激活的源启用", { ...mirrored, LX_SOURCE_LIST: JSON.stringify([off, good, { ...idle, active: true }]) }],
  ];
  for (const [label, values, overrides] of variants) {
    reset();
    enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(before, "rev-1"));
    await global.loadConfig();
    global.markDirty();
    els.get("#lx-url").value = "file:///draft.js";
    enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(
      { id: "slow.js", name: "慢源", url: slow.url, code: "resolve_timeout", at: Math.floor(Date.now() / 1000) }));
    enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(values, "rev-other", overrides));
    await global.loadStatus();
    assert.strictEqual(vm.runInThisContext("JSON.stringify(lxSourceList.map((i) => i.active))"), "[true,true,false]", label);
    assert.strictEqual(vm.runInThisContext("currentConfigRevision"), "rev-1", label);
    assert.strictEqual(vm.runInThisContext("dirty"), true, label);
    assert.strictEqual(els.get("#lx-url").value, "file:///draft.js", label);
  }
});

test("洛雪源自动改为未激活：用户取消再激活明确选择重试，保留激活和名称草稿", async () => {
  reset();
  const slow = { name: "旧名", url: "https://example.com/slow.js", active: true, id: "slow.js" };
  const before = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([slow]), LX_SOURCE_URL: slow.url };
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(before, "rev-1"));
  await global.loadConfig();
  global.deactivateLxSource(0);
  global.activateLxSource(0);
  els.get("#lx-url").value = slow.url;
  els.get("#lx-name").value = "本地改名";
  await els.get("#lx-add").dispatch("click");
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus({ ...slow, code: "resolve_timeout", at: Date.now() / 1000 }));
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig({ ...before,
    LX_SOURCE_LIST: JSON.stringify([{ ...slow, active: false }]), LX_SOURCE_URL: "" }, "rev-2"));
  await global.loadStatus();
  assert.strictEqual(vm.runInThisContext("currentConfigRevision"), "rev-2");
  assert.deepStrictEqual(vm.runInThisContext("lxSourceList[0]"), { ...slow, name: "本地改名" });
  assert.strictEqual(vm.runInThisContext("dirty && lxSourceListDirty"), true);
});

test("洛雪源自动改为未激活：旧单源没有列表或仅有空列表，保留兼容项和显示名", async () => {
  for (const [present, renamed] of [[false, false], [true, false], [true, true]]) {
    reset();
    const pointer = "file:///data/lxmusic/uploads/%E6%85%A2%E6%BA%90.js";
    const marker = { id: "慢源.js", name: "公益源", url: "file:///data/lxserver/慢源.js", code: "resolve_timeout", at: Date.now() / 1000 };
    const before = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: "[]", LX_SOURCE_URL: pointer };
    const presence = { FNMUSIC_LX_ENABLED: true, LX_SOURCE_URL: true, ...(present ? { LX_SOURCE_LIST: true } : {}) };
    enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(before, "rev-1", { presence }));
    await global.loadConfig();
    if (renamed) {
      global.deactivateLxSource(0);
      els.get("#lx-url").value = pointer;
      els.get("#lx-name").value = marker.id; // 显式选择默认文件名，也不能被运行时名称覆盖
      await els.get("#lx-add").dispatch("click");
    }
    els.get("#lx-url").value = "file:///draft.js";
    const item = { name: marker.name, url: pointer, id: marker.id, active: false };
    enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(marker));
    enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig({ ...before,
      LX_SOURCE_LIST: JSON.stringify([item]), LX_SOURCE_URL: "" }, "rev-2"));
    await global.loadStatus();
    assert.strictEqual(vm.runInThisContext("currentConfigRevision"), "rev-2");
    assert.deepStrictEqual(vm.runInThisContext("lxSourceList"), [renamed ? { ...item, name: marker.id } : item]);
    assert.strictEqual(els.get("#lx-url").value, "file:///draft.js");
  }
});

test("保存等待目录检查时收到自动停用补丁：旧表单用旧版本提交，冲突后保留草稿", async () => {
  reset();
  const slow = { name: "慢源", url: "https://example.com/slow.js", active: true, id: "slow.js" };
  const before = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([slow]), LX_SOURCE_URL: slow.url };
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(before, "rev-1"));
  await global.loadConfig();
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
    ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  els.get("#dir-cache").value = "/test/draft";
  global.markDirty();
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  enqueue("/app/fnmusic-ext/api/fs-check", { __rawResponse: true, resp: { ok: true, status: 200, json: () => pending } });
  try {
    const save = global.saveConfig();
    enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus({ ...slow, code: "resolve_timeout", at: Date.now() / 1000 }));
    enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig({ ...before,
      LX_SOURCE_LIST: JSON.stringify([{ ...slow, active: false }]), LX_SOURCE_URL: "" }, "rev-2"));
    await global.loadStatus();
    assert.strictEqual(vm.runInThisContext("currentConfigRevision"), "rev-2");
    enqueue("/app/fnmusic-ext/api/config", { __rawResponse: true,
      resp: { ok: false, status: 409, json: async () => ({ detail: "配置已被修改" }) } });
    release({ ok: true, exists: true, writable: true });
    await save;
    const put = JSON.parse(fetchCalls.find((call) => call.method === "PUT").body);
    assert.strictEqual(put.base_revision, "rev-1");
    assert.strictEqual(JSON.parse(put.values.LX_SOURCE_LIST)[0].active, true);
    assert.strictEqual(els.get("#dir-cache").value, "/test/draft");
    assert.strictEqual(vm.runInThisContext("dirty && !lxSourceList[0].active"), true);
    assert.match(els.get("#toast").textContent, /配置已被修改/);
  } finally {
    release({ ok: true, exists: true, writable: true });
    global.document.querySelectorAll = qsa;
  }
});

test("saveConfig：旧页面提交已被自动改为未激活的源 → 黄色提示说明原因，不重复弹", async () => {
  reset();
  const items = [{ name: "慢源", url: "https://example.com/slow.js", active: true }];
  const before = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify(items) };
  enqueue("/app/fnmusic-ext/api/config", { values: before });
  await global.loadConfig();
  global.markDirty();
  enqueue("/app/fnmusic-ext/api/config", {
    ok: true, changed: ["LX_SOURCE_LIST"],
    actions: [{ kind: "lx_activate", op: "deactivate", source: "慢源", url: items[0].url, ok: true, auto_disabled: true }],
    warnings: [{ source: "慢源", url: items[0].url, message: "启动失败，已自动改为未激活",
                 category: "runtime", auto_disabled: true, saved_active: false,
                 reason: "startup_timeout", code: "resolve_timeout" }],
  }, { values: { ...before, LX_SOURCE_URL: "", LX_SOURCE_LIST: JSON.stringify([{ ...items[0], active: false }]) } });
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
    ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try { await global.saveConfig(); } finally { global.document.querySelectorAll = qsa; }
  const message = els.get("#toast").textContent;
  assert.ok(message.includes("已保存 1 项"), message);
  assert.strictEqual(message.split("「慢源」启动时初始化超时，已自动改为未激活").length, 2, "只说明一次：" + message);
  assert.ok(!message.includes("取消激活成功"), message);
  assert.strictEqual(els.get("#toast").className, "toast warn");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
});

test("saveConfig：保存时刚拉起洛雪并自动改为未激活 → 并入保存提示", async () => {
  reset();
  const slow = { name: "慢源", url: "https://example.com/slow.js", active: true, id: "slow.js" };
  const before = { FNMUSIC_LX_ENABLED: "true", LX_SOURCE_LIST: JSON.stringify([slow]), LX_SOURCE_URL: slow.url };
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig(before, "rev-1"));
  await global.loadConfig();
  global.markDirty();
  enqueue("/app/fnmusic-ext/api/config", { ...lxMirroredConfig(before, "rev-2"), new_revision: "rev-2",
    ok: true, changed: [], actions: [], warnings: [] });
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(
    { id: "slow.js", name: "慢源", url: slow.url, code: "source_file_missing", at: Math.floor(Date.now() / 1000) }));
  enqueue("/app/fnmusic-ext/api/config", lxMirroredConfig({ ...before,
    LX_SOURCE_LIST: JSON.stringify([{ ...slow, active: false }]), LX_SOURCE_URL: "" }, "rev-3"));
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) => sel === "input[name=provider]"
    ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  try { await global.saveConfig(); } finally { global.document.querySelectorAll = qsa; }
  const message = els.get("#toast").textContent;
  assert.strictEqual(message, "配置无变化；洛雪源「慢源」启动时脚本文件丢失，已自动改为未激活，确认脚本可用后可点「激活」");
  assert.strictEqual(els.get("#toast").className, "toast warn");
  assert.strictEqual(vm.runInThisContext("JSON.stringify(lxSourceList.map((i) => i.active))"), "[false]");
});

test("startPreview：临时启动洛雪后把自动改为未激活的源并进提示", async () => {
  reset();
  const entry = { id: "slow.js", name: "慢源", url: "https://example.com/slow.js", code: "resolve_timeout",
    at: Math.floor(Date.now() / 1000) };
  const previewMessage = "已临时启动 洛雪自定义源（预览）：5 分钟内未保存将自动停止";
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  enqueue("/app/fnmusic-ext/api/preview", { ok: true, preview: true, seconds_left: 300 });
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(entry));
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  assert.strictEqual(await global.startPreview("lxmusic"), true);
  assert.strictEqual(els.get("#toast").className, "toast warn");
  assert.strictEqual(els.get("#toast").textContent,
    `${previewMessage}；洛雪源「慢源」启动时初始化超时，已自动改为未激活，确认脚本可用后可点「激活」`);
  // 同一事件已经提示过：再次临时启动只提示启动结果
  enqueue("/app/fnmusic-ext/api/preview", { ok: true, preview: true, seconds_left: 300 });
  enqueue("/app/fnmusic-ext/api/status", lxAutoDisabledStatus(entry));
  assert.strictEqual(await global.startPreview("lxmusic"), true);
  assert.strictEqual(els.get("#toast").textContent, previewMessage);
});

test("洛雪测试：服务失败直接显示，不拉预览或重复校验", async () => {
  reset();
  $("#lx-url").value = "https://example.com/source.js";
  enqueue("/app/fnmusic-ext/api/lx/verify", new Error("洛雪脚本服务 lxserver 不可连接"));
  $("#lx-test").dispatch("click");
  await tick(0);
  assert.ok($("#lx-report").textContent.includes("lxserver 不可连接"));
  assert.strictEqual(global.fetchCalls.filter((c) => c.path.endsWith("/api/lx/verify")).length, 1);
  assert.strictEqual(global.fetchCalls.filter((c) => c.path.endsWith("/api/preview")).length, 0);
});

test("lxUploadScript：就绪补启交给后端，失败不再重复提交", async () => {
  reset();
  // issue #78：后端负责补启 lxserver/lxmusic；前端只提交一次，失败直接上抛
  enqueue("/app/fnmusic-ext/api/lx/upload", new Error("洛雪脚本服务 lxserver 不可连接"));
  let rejected = false;
  try {
    await global.lxUploadScript("a.js", "/*s*/");
  } catch (_) {
    rejected = true;
  }
  assert.strictEqual(rejected, true);
  // 提交次数必须为 1（重复提交会把同一脚本导入两次）
  const uploads = global.fetchCalls.filter((c) => c.path === "/app/fnmusic-ext/api/lx/upload");
  assert.strictEqual(uploads.length, 1);
});

test("网易账号歌单开关：loadConfig 回填 + collectConfig 收集", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_NETEASE_MY_PLAYLISTS: "true" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#netease-my-playlists").checked, true);
  els.get("#netease-my-playlists").checked = false;
  assert.strictEqual(global.collectConfig().FNMUSIC_NETEASE_MY_PLAYLISTS, false);
  // 回填 false：缺省/关闭都表现为未勾选
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_NETEASE_MY_PLAYLISTS: "false" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#netease-my-playlists").checked, false);
});

test("网易云歌单常驻开关：loadConfig 回填 + collectConfig 收集", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_NETEASE_PLAYLIST_RESIDENT: "true" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#netease-playlist-resident").checked, true);
  els.get("#netease-playlist-resident").checked = false;
  assert.strictEqual(global.collectConfig().FNMUSIC_NETEASE_PLAYLIST_RESIDENT, false);
  // 回填 false：缺省/关闭都表现为未勾选
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_NETEASE_PLAYLIST_RESIDENT: "false" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#netease-playlist-resident").checked, false);
});

test("网易云歌单常驻：勾选时自动带出账号歌单开关", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  const resident = els.get("#netease-playlist-resident");
  const myPlaylists = els.get("#netease-my-playlists");
  assert.strictEqual(myPlaylists.checked, false);
  resident.checked = true;
  resident.dispatch("change");
  assert.strictEqual(myPlaylists.checked, true);
});

test("网易云歌单常驻：未登录置灰 / 登录恢复可用", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: false } });
  await global.syncNeteaseAccount();
  assert.strictEqual(els.get("#netease-playlist-resident").disabled, true);
  reset();
  enqueue("/app/fnmusic-ext/api/netease/auth/status", { ok: true, data: { logged_in: true, nickname: "小明" } });
  await global.syncNeteaseAccount();
  assert.strictEqual(els.get("#netease-playlist-resident").disabled, false);
});

test("自动下载歌词开关：loadConfig 回填 + collectConfig 收集", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_LYRIC_AUTO_DL: "true" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#lyric-auto-dl").checked, true);
  els.get("#lyric-auto-dl").checked = false;
  assert.strictEqual(global.collectConfig().FNMUSIC_LYRIC_AUTO_DL, false);
  // 缺省/关闭都表现为未勾选（默认关）
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#lyric-auto-dl").checked, false);
});

test("储存目录：loadConfig 回填 + collectConfig 收集 + 格式/互斥校验", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_CACHE_DIR: "/vol2/cache", FNMUSIC_TEE_SAVE_DIR: "/vol1/music" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#dir-cache").value, "/vol2/cache");
  assert.strictEqual(els.get("#dir-download").value, "/vol1/music");
  const values = global.collectConfig();
  assert.strictEqual(values.FNMUSIC_CACHE_DIR, "/vol2/cache");
  assert.strictEqual(values.FNMUSIC_TEE_SAVE_DIR, "/vol1/music");
  // 互为父子 → 拒绝
  els.get("#dir-cache").value = "/vol1/music/sub";
  assert.throws(() => global.collectConfig(), /父子/);
  // 相对路径 / .. → 拒绝
  els.get("#dir-cache").value = "vol2/cache";
  assert.throws(() => global.collectConfig(), /绝对路径/);
  els.get("#dir-cache").value = "/vol1/../etc";
  assert.throws(() => global.collectConfig(), /\.\./);
  // 恢复合法值 → 通过
  els.get("#dir-cache").value = "/vol2/cache";
  assert.strictEqual(global.collectConfig().FNMUSIC_CACHE_DIR, "/vol2/cache");
});

test("下载目录输入即标脏（保存路径已在边听边存页移除，此处为唯一入口）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  els.get("#dir-download").value = "/vol1/new";
  els.get("#dir-download").dispatch("input");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
});

test("目录输入防抖 fs-check：目录不存在但父目录可写 → warn 提示", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  enqueue("/app/fnmusic-ext/api/fs-check", { ok: true, path: "/vol1/new", exists: false, writable: true });
  els.get("#dir-download").value = "/vol1/new";
  els.get("#dir-download").dispatch("input");
  await tick(560); // 防抖 500ms 后校验
  assert.strictEqual(els.get("#dir-download-check").hidden, false);
  assert.ok(els.get("#dir-download-check").textContent.includes("自动创建"));
  assert.strictEqual(els.get("#dir-download-check").className.includes("warn"), true);
});

test("目录输入防抖 fs-check：清空输入隐藏状态行", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  els.get("#dir-cache").value = "";
  els.get("#dir-cache").dispatch("input");
  await tick(560);
  assert.strictEqual(els.get("#dir-cache-check").hidden, true);
});

test("saveConfig：fs-check 目录不可写 → 阻断保存（不发 PUT）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  els.get("#dir-cache").value = "/vol2/ro";
  enqueue("/app/fnmusic-ext/api/fs-check", { ok: true, path: "/vol2/ro", exists: true, writable: false });
  await global.saveConfig();
  assert.ok(!fetchCalls.some((c) => c.method === "PUT"), "不可写时不得发 PUT /api/config");
  assert.ok(els.get("#toast").textContent.includes("不可用"));
});

test("saveConfig：fs-check 不可用（直连 501/网络错误）→ 降级放行保存", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  els.get("#dir-cache").value = "/vol2/ok";
  enqueue("/app/fnmusic-ext/api/fs-check", new Error("直连模式不支持目录权限校验"));
  await global.saveConfig();
  assert.ok(fetchCalls.some((c) => c.method === "PUT" && c.path === "/app/fnmusic-ext/api/config"));
});

test("版本标签：正式/预发布新旧API均只显示一个v前缀", async () => {
  for (const version of ["2.11.0", "v2.11.0", "2.11.0e", "v2.11.0e"]) {
    const expected = `v${version.replace(/^v/, "")}`;
    enqueue("/app/fnmusic-ext/api/status", {
      version, current_provider: "none", processes: {}, services: {}, lx_source: null,
    });
    await global.loadStatus();
    assert.strictEqual(els.get("#brand-version").textContent, expected);
    enqueue("/app/fnmusic-ext/api/about", { ok: true, version, logs: [], disclaimer: [] });
    await global.loadAbout();
    assert.strictEqual(els.get("#about-version").textContent, expected);
    enqueue("/app/fnmusic-ext/api/update-check", {
      ...UPDATE_PAYLOAD, current_version: version,
      latest: { ...UPDATE_PAYLOAD.latest, version },
    });
    await global.checkUpdate();
    global.openUpdateModal();
    assert.strictEqual(els.get("#update-modal-version").textContent, expected);
  }
});

/* ------------------------------------------------ 关于页 ------------------- */
test("loadAbout：版本/部署徽章/免责声明/日志清单渲染，donate=false 隐藏打赏", async () => {
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "docker",
    author: "javycoder", author_url: "https://github.com/javycoder",
                repo_url: "https://github.com/javycoder/fnos_music_ext",
    issues_url: "https://github.com/javycoder/fnos_music_ext/issues",
    disclaimer: [
      { title: "本项目基于 MIT 许可证开源", text: "仅限个人技术研究" },
      { title: "不托管受版权保护的音频", text: "" },
    ],
    donate: false,
    logs: [{ name: "proxy.log", size: 2048, mtime: 1 }, { name: "webui.log", size: 512, mtime: 1 }],
    log_retention_days: 3,
  });
  await global.loadAbout();
  assert.strictEqual(global.document.querySelector("#about-version").textContent, "v2.8.0e");
  assert.strictEqual(global.document.querySelector("#about-deploy").textContent, "Docker 部署");
  const html = global.document.querySelector("#about-disclaimer").innerHTML;
  assert.ok(html.includes("本项目基于 MIT 许可证开源") && html.includes("仅限个人技术研究"));
  assert.ok(global.document.querySelector("#about-logs").innerHTML.includes("proxy.log"));
  assert.ok(global.document.querySelector("#about-logs").innerHTML.includes("2.0 KB"));
  assert.strictEqual(global.document.querySelector("#about-donate").hidden, true);
  assert.strictEqual(global.document.querySelector("#about-disclaimer-card").hidden, false);
});

test("loadAbout：donate=true 展示打赏卡片并指向静态二维码", async () => {
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "native",
    disclaimer: [], donate: true, logs: [], log_retention_days: 3,
  });
  await global.loadAbout();
  assert.strictEqual(global.document.querySelector("#about-donate").hidden, false);
  assert.strictEqual(
    global.document.querySelector("#about-donate-img").src,
    "/app/fnmusic-ext/static/alipay.png",
  );
  // 解析不到免责声明时隐藏该卡片
  assert.strictEqual(global.document.querySelector("#about-disclaimer-card").hidden, true);
});

test("loadAbout：旧接口兼容 donate=true（仅支付宝，微信不请求）", async () => {
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "native",
    disclaimer: [], donate: true, logs: [], log_retention_days: 3,
  });
  await global.loadAbout();
  assert.strictEqual(global.document.querySelector("#about-donate").hidden, false);
  assert.strictEqual(global.document.querySelector("#about-donate-alipay").hidden, false);
  assert.strictEqual(
    global.document.querySelector("#about-donate-img").getAttribute("src"),
    "/app/fnmusic-ext/static/alipay.png",
  );
  assert.strictEqual(global.document.querySelector("#about-donate-wechat").hidden, true);
  assert.strictEqual(global.document.querySelector("#about-donate-wechat-img").hasAttribute("src"), false);
});

test("loadAbout：四组合显隐与二维码请求行为", async () => {
  const cases = [
    {
      name: "双无：无码全隐藏且不请求任何图片",
      payload: { donate: false, donate_alipay: false, donate_wechat: false },
      expectCard: true, expectWechat: true, expectAlipay: true,
      wechatHasSrc: false, alipayHasSrc: false,
    },
    {
      name: "双有：双码均显示且指向对应静态图片",
      payload: { donate: true, donate_alipay: true, donate_wechat: true },
      expectCard: false, expectWechat: false, expectAlipay: false,
      wechatHasSrc: true, alipayHasSrc: true,
      expectWechatSrc: "/app/fnmusic-ext/static/wechat.png",
      expectAlipaySrc: "/app/fnmusic-ext/static/alipay.png",
    },
    {
      name: "仅微信：微信显示有码，支付宝隐藏且不请求",
      payload: { donate: false, donate_alipay: false, donate_wechat: true },
      expectCard: false, expectWechat: false, expectAlipay: true,
      wechatHasSrc: true, alipayHasSrc: false,
      expectWechatSrc: "/app/fnmusic-ext/static/wechat.png",
    },
    {
      name: "仅支付宝：支付宝显示有码，微信隐藏且不请求",
      payload: { donate: true, donate_alipay: true, donate_wechat: false },
      expectCard: false, expectWechat: true, expectAlipay: false,
      wechatHasSrc: false, alipayHasSrc: true,
      expectAlipaySrc: "/app/fnmusic-ext/static/alipay.png",
    },
  ];

  for (const c of cases) {
    enqueue("/app/fnmusic-ext/api/about", {
      ok: true, version: "2.8.0e", deploy_mode: "native",
      disclaimer: [], ...c.payload, logs: [], log_retention_days: 3,
    });
    await global.loadAbout();
    assert.strictEqual(
      global.document.querySelector("#about-donate").hidden,
      c.expectCard,
      `${c.name} - #about-donate hidden 期望 ${c.expectCard}`,
    );
    assert.strictEqual(
      global.document.querySelector("#about-donate-wechat").hidden,
      c.expectWechat,
      `${c.name} - #about-donate-wechat hidden 期望 ${c.expectWechat}`,
    );
    assert.strictEqual(
      global.document.querySelector("#about-donate-alipay").hidden,
      c.expectAlipay,
      `${c.name} - #about-donate-alipay hidden 期望 ${c.expectAlipay}`,
    );
    const wechatImg = global.document.querySelector("#about-donate-wechat-img");
    const alipayImg = global.document.querySelector("#about-donate-img");
    assert.strictEqual(
      wechatImg.hasAttribute("src"),
      c.wechatHasSrc,
      `${c.name} - 微信图片 src 属性存在性期望 ${c.wechatHasSrc}`,
    );
    if (c.wechatHasSrc) {
      assert.strictEqual(wechatImg.getAttribute("src"), c.expectWechatSrc);
    }
    assert.strictEqual(
      alipayImg.hasAttribute("src"),
      c.alipayHasSrc,
      `${c.name} - 支付宝图片 src 属性存在性期望 ${c.alipayHasSrc}`,
    );
    if (c.alipayHasSrc) {
      assert.strictEqual(alipayImg.getAttribute("src"), c.expectAlipaySrc);
    }
  }
});

test("loadAbout：重复 load 清除隐藏图片 src 防止无效请求或残留", async () => {
  const wechatImg = global.document.querySelector("#about-donate-wechat-img");
  const alipayImg = global.document.querySelector("#about-donate-img");

  // 1. 第一次 load：双码全有
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "docker",
    disclaimer: [], donate: true, donate_alipay: true, donate_wechat: true, logs: [],
  });
  await global.loadAbout();
  assert.strictEqual(wechatImg.getAttribute("src"), "/app/fnmusic-ext/static/wechat.png");
  assert.strictEqual(alipayImg.getAttribute("src"), "/app/fnmusic-ext/static/alipay.png");

  // 2. 第二次 load：仅微信，支付宝隐藏并清除 src（无 src 属性）
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "docker",
    disclaimer: [], donate: false, donate_alipay: false, donate_wechat: true, logs: [],
  });
  await global.loadAbout();
  assert.strictEqual(global.document.querySelector("#about-donate").hidden, false);
  assert.strictEqual(global.document.querySelector("#about-donate-wechat").hidden, false);
  assert.strictEqual(wechatImg.getAttribute("src"), "/app/fnmusic-ext/static/wechat.png");
  assert.strictEqual(global.document.querySelector("#about-donate-alipay").hidden, true);
  assert.strictEqual(alipayImg.hasAttribute("src"), false, "支付宝二维码隐藏时必须移除 src 属性以防发起请求");

  // 3. 第三次 load：双无，全部隐藏且两者 src 均被清除
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "docker",
    disclaimer: [], donate: false, donate_alipay: false, donate_wechat: false, logs: [],
  });
  await global.loadAbout();
  assert.strictEqual(global.document.querySelector("#about-donate").hidden, true);
  assert.strictEqual(global.document.querySelector("#about-donate-wechat").hidden, true);
  assert.strictEqual(global.document.querySelector("#about-donate-alipay").hidden, true);
  assert.strictEqual(wechatImg.hasAttribute("src"), false, "双无时微信图片不得保留 src 属性");
  assert.strictEqual(alipayImg.hasAttribute("src"), false, "双无时支付宝图片不得保留 src 属性");
});

test("exportLogs：走 /api/logs/export 并以 a[download] 触发下载", async () => {
  enqueue("/app/fnmusic-ext/api/logs/export", {
    __rawResponse: true,
    resp: {
      ok: true, status: 200,
      headers: { get: (n) => (String(n).toLowerCase() === "content-disposition"
        ? 'attachment; filename="fnmusic-logs-20261010220000-aaaaaaaa.zip"' : null) },
      blob: async () => ({ __blob: true }),
    },
  });
  await global.exportLogs();
  assert.ok(fetchCalls.some((c) => c.method === "GET" && c.path === "/app/fnmusic-ext/api/logs/export"));
  assert.strictEqual(createdUrls.length, 1);  // blob → objectURL
  // 下载文件名取自 Content-Disposition 并展示在导出备注
  assert.ok(global.document.querySelector("#log-export-note").textContent.includes(
    "fnmusic-logs-20261010220000-aaaaaaaa.zip"));
  assert.ok(global.document.querySelector("#log-export-note").textContent.includes("已发起下载"));
});

test("移动端先准备 ZIP，再通过系统文件分享", async () => {
  let shared = null;
  const restoreNavigator = replaceNavigator({
    canShare: (data) => !!(data && data.files && data.files.length),
    share: async (data) => { shared = data; },
  });
  const originalMatchMedia = global.window.matchMedia;
  global.window.matchMedia = () => ({ matches: true });
  try {
    enqueue("/app/fnmusic-ext/api/logs/export", {
      __rawResponse: true,
      resp: {
        ok: true, status: 200,
        headers: { get: () => 'attachment; filename="fnmusic-logs-20261010220000-bbbbbbbb.zip"' },
        blob: async () => ({ __blob: true }),
      },
    });
    await global.exportLogs();
    assert.strictEqual(global.document.querySelector("#log-share-btn").hidden, false);
    await global.sharePreparedLogs();
    assert.strictEqual(shared.files[0].name, "fnmusic-logs-20261010220000-bbbbbbbb.zip");
    assert.ok(global.document.querySelector("#log-export-note").textContent.includes("系统分享流程已结束"));
    assert.strictEqual(global.document.querySelector("#log-export-btn").disabled, false);
  } finally {
    restoreNavigator();
    global.window.matchMedia = originalMatchMedia;
    global.clearPreparedLogShare(false);
  }
});

test("移动端系统分享取消后保留已准备的 ZIP", async () => {
  const restoreNavigator = replaceNavigator({
    canShare: (data) => !!(data && data.files && data.files.length),
    share: async () => {
      const error = new Error("cancel");
      error.name = "AbortError";
      throw error;
    },
  });
  const originalMatchMedia = global.window.matchMedia;
  global.window.matchMedia = () => ({ matches: true });
  try {
    enqueue("/app/fnmusic-ext/api/logs/export", {
      __rawResponse: true,
      resp: {
        ok: true, status: 200,
        headers: { get: () => 'attachment; filename="fnmusic-logs-20261010220000-dddddddd.zip"' },
        blob: async () => ({ __blob: true }),
      },
    });
    await global.exportLogs();
    await global.sharePreparedLogs();
    assert.ok(global.document.querySelector("#log-export-note").textContent.includes("已取消分享"));
    assert.strictEqual(global.document.querySelector("#log-share-btn").hidden, false);
  } finally {
    restoreNavigator();
    global.window.matchMedia = originalMatchMedia;
    global.clearPreparedLogShare(false);
  }
});

test("NAS 导出选择目录、显示路径并支持复制和定位", async () => {
  const originalLoadTrimSdk = global.loadTrimSdk;
  const picked = [];
  const restoreNavigator = replaceNavigator({
    clipboard: { writeText: async (text) => { picked.push(["copy", text]); } },
  });
  global.loadTrimSdk = async () => ({
    pickUserFile: async (options) => {
      picked.push(options);
      return { data: ["/vol1/music"] };
    },
    openFileManager: async (path) => { picked.push(["open", path]); },
  });
  try {
    enqueue("/app/fnmusic-ext/api/logs/export", {
      ok: true,
      filename: "fnmusic-logs-20261010220000-cccccccc.zip",
      path: "/vol1/music/fnmusic-logs-20261010220000-cccccccc.zip",
    });
    await global.exportLogsToNas();
    assert.strictEqual(picked[0].directory, true);
    assert.ok(global.document.querySelector("#log-export-note").textContent.includes("已保存"));
    assert.strictEqual(global.document.querySelector("#log-export-path").textContent,
      "/vol1/music/fnmusic-logs-20261010220000-cccccccc.zip");
    assert.strictEqual(global.document.querySelector("#log-export-result").hidden, false);
    const post = fetchCalls.find((call) => call.method === "POST" && call.path === "/app/fnmusic-ext/api/logs/export");
    assert.deepStrictEqual(JSON.parse(post.body), { directory: "/vol1/music" });
    await global.copyLogExportPath();
    await global.openLogExportFolder();
    assert.deepStrictEqual(picked.slice(1), [
      ["copy", "/vol1/music/fnmusic-logs-20261010220000-cccccccc.zip"],
      ["open", "/vol1/music"],
    ]);
  } finally {
    global.loadTrimSdk = originalLoadTrimSdk;
    restoreNavigator();
  }
});

test("NAS 选择取消与服务端失败不显示保存成功", async () => {
  const originalLoadTrimSdk = global.loadTrimSdk;
  global.loadTrimSdk = async () => ({
    pickUserFile: async () => ({ data: [] }),
  });
  try {
    await global.exportLogsToNas();
    assert.ok(global.document.querySelector("#log-export-note").textContent.includes("已取消选择目录"));
  } finally {
    global.loadTrimSdk = originalLoadTrimSdk;
  }
  global.loadTrimSdk = async () => ({
    pickUserFile: async () => ({ data: ["/vol1/music"] }),
  });
  enqueue("/app/fnmusic-ext/api/logs/export", new Error("disk full"));
  try {
    await global.exportLogsToNas();
    assert.strictEqual(global.document.querySelector("#log-export-note").textContent, "");
    assert.strictEqual(global.document.querySelector("#log-export-result").hidden, true);
  } finally {
    global.loadTrimSdk = originalLoadTrimSdk;
  }
});

test("SDK 初始化失败时给出明确入口提示", async () => {
  const originalLoadTrimSdk = global.loadTrimSdk;
  global.loadTrimSdk = async () => false;
  try {
    await global.exportLogsToNas();
    assert.ok(global.document.querySelector("#log-export-note").textContent.includes("飞牛 App 或飞牛桌面"));
  } finally {
    global.loadTrimSdk = originalLoadTrimSdk;
  }
});

test("独立浏览器引导从飞牛入口保存到 NAS", async () => {
  const originalLoadTrimSdk = global.loadTrimSdk;
  global.loadTrimSdk = async () => ({
    isStandaloneWeb: true,
    pickUserFile: async () => {
      throw new Error("must not pick");
    },
  });
  try {
    await global.exportLogsToNas();
    assert.ok(global.document.querySelector("#log-export-note").textContent.includes("请从飞牛 App 或飞牛桌面打开"));
  } finally {
    global.loadTrimSdk = originalLoadTrimSdk;
  }
});

test("switchPage('about') 懒加载关于数据", async () => {
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "docker",
    disclaimer: [], donate: false, logs: [], log_retention_days: 3,
  });
  global.switchPage("about");
  await new Promise((r) => realSetTimeout(r, 0));  // 等 fetch 微任务
  assert.ok(fetchCalls.some((c) => c.path === "/app/fnmusic-ext/api/about"));
});

/* ------------------------------------------------ 检查更新 ------------------ */
// 真实 DOM 有两处"关于"入口（桌面侧栏 + 移动底栏），红点必须两处同时显隐；
// 元素须经 document.querySelector 创建后登记（els.get 不会自动建桩）
qsaRegistry.set(".nav-dot", [
  global.document.querySelector("#nav-dot-desktop"),
  global.document.querySelector("#nav-dot-mobile"),
]);
const UPDATE_PAYLOAD = {
  ok: true, current_version: "2.8.3", has_update: true, source: "github", checked_at: 1,
  latest: {
    version: "2.9.0", name: "fnmusic-ext 2.9.0", published_at: "2026-10-11T08:00:00Z",
    changelog: "关于页新增检查更新", html_url: "https://github.com/javycoder/fnos_music_ext/releases/tag/v2.9.0",
  },
};

test("检查更新：has_update → 两处红点与 NEW 常亮；无更新 → 全部隐藏", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", { ok: true, current_version: "2.8.3", has_update: false });
  await global.checkUpdate();
  assert.strictEqual(els.get("#nav-dot-desktop").hidden, true);
  assert.strictEqual(els.get("#nav-dot-mobile").hidden, true);
  assert.strictEqual(els.get("#about-new").hidden, true);
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  await global.checkUpdate();
  assert.strictEqual(els.get("#nav-dot-desktop").hidden, false);
  assert.strictEqual(els.get("#nav-dot-mobile").hidden, false);
  assert.strictEqual(els.get("#about-new").hidden, false);
});

test("检查更新：接口失败静默，不炸不弹错", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", new Error("服务器失联"));
  await global.checkUpdate();  // 不应抛出
  assert.ok(fetchCalls.some((c) => c.path === "/app/fnmusic-ext/api/update-check"));
  assert.strictEqual(els.get("#toast").textContent, "");  // 没有弹错误提示
});

test("openUpdateModal：填充版本/日期/changelog/升级链接（跟随检查源）", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  await global.checkUpdate();
  global.openUpdateModal();
  assert.strictEqual(els.get("#update-modal").hidden, false);
  assert.strictEqual(els.get("#update-modal-version").textContent, "v2.9.0");
  assert.strictEqual(els.get("#update-modal-date").textContent, "2026-10-11");
  assert.strictEqual(els.get("#update-modal-changelog").textContent, "关于页新增检查更新");
  assert.strictEqual(els.get("#update-upgrade-btn").href, "https://github.com/javycoder/fnos_music_ext/releases/tag/v2.9.0");
});

test("updateModal：取消按钮与遮罩空白点击均可关闭", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  await global.checkUpdate();
  global.openUpdateModal();
  els.get("#update-cancel-btn").dispatch("click");
  assert.strictEqual(els.get("#update-modal").hidden, true);
  global.openUpdateModal();
  els.get("#update-modal").dispatch("click");  // 桩上 target/currentTarget 均为 undefined，等价点空白处
  assert.strictEqual(els.get("#update-modal").hidden, true);
});

test("openUpdateModal：无更新信息时不弹窗（守卫）", async () => {
  // 先覆盖上一用例可能遗留的 has_update 状态
  enqueue("/app/fnmusic-ext/api/update-check", { ok: true, current_version: "2.8.3", has_update: false });
  await global.checkUpdate();
  els.get("#update-modal").hidden = true;
  global.openUpdateModal();
  assert.strictEqual(els.get("#update-modal").hidden, true);
});

test("switchPage('about') 顺带触发检查更新", async () => {
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true, version: "2.8.0e", deploy_mode: "docker",
    disclaimer: [], donate: false, logs: [], log_retention_days: 3,
  });
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  global.switchPage("about");
  await new Promise((r) => realSetTimeout(r, 0));
  assert.ok(fetchCalls.some((c) => c.path === "/app/fnmusic-ext/api/update-check"));
  assert.strictEqual(els.get("#nav-dot-desktop").hidden, false);
});

const SELF_UPDATE_PATH = "/app/fnmusic-ext/api/self-update";
const UPDATE_CAPABILITY = { ok: true, capability: { allowed: true, native_upgrade: true, backend: "native" } };
const updateTarget = (id = "snap-1") => ({ ok: true, target: {
  target_id: id, tag: "v2.9.0", formal_base: "2.9.0", install_version: "2.9.0-0",
  architecture: "amd64", source: "gitee",
} });
const updateJob = (status, extra = {}) => ({ ok: true, job: {
  id: "job-1", status, phase: "downloading", source: "gitee",
  downloaded_bytes: 5242880, total_bytes: 10485760, ...extra,
} });
async function readySelfUpdate(id = "snap-1") {
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  enqueue(SELF_UPDATE_PATH, UPDATE_CAPABILITY);
  enqueue(`${SELF_UPDATE_PATH}/target`, updateTarget(id));
  await global.checkUpdate();
  global.openUpdateModal();
  await tick(0);
}
function deferredUpdateResponse() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { response: { __rawResponse: true, resp: { ok: true, status: 200, json: () => promise } }, resolve };
}

test("openUpdateModal：准备中默认禁用，能力与快照均成功才允许安装，手动下载仅备用", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  const pending = deferredUpdateResponse();
  enqueue(SELF_UPDATE_PATH, pending.response);
  enqueue(`${SELF_UPDATE_PATH}/target`, updateTarget());
  await global.checkUpdate();
  global.openUpdateModal();
  assert.strictEqual(els.get("#update-install-btn").disabled, true);
  assert.ok(els.get("#update-modal-prompt").textContent.includes("准备中"));
  await global.startSelfUpdate();
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 0);
  pending.resolve(UPDATE_CAPABILITY);
  await tick(0);
  assert.strictEqual(els.get("#update-install-btn").disabled, false);
  assert.ok(els.get("#update-modal-prompt").textContent.includes("是否下载并安装 v2.9.0（安装版本 2.9.0-0）？"));
  assert.strictEqual(els.get("#update-upgrade-btn").hidden, false);
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  assert.ok(/class="btn" id="update-upgrade-btn"[^>]*>手动下载安装包（备用）/.test(html));
});

test("自动安装：能力未开放、无权限或旧后端缺能力均禁用并解释原因", async () => {
  for (const capability of [
    { allowed: true, native_upgrade: false, reason: "原生升级后端尚未开放", error_code: "native_upgrade_unavailable" },
    { allowed: false, native_upgrade: true, reason: "仅管理员可用", error_code: "admin_required" },
    {},
  ]) {
    reset();
    enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
    enqueue(SELF_UPDATE_PATH, { ok: true, capability });
    await global.checkUpdate();
    global.openUpdateModal();
    await tick(0);
    assert.strictEqual(els.get("#update-install-btn").disabled, true);
    assert.strictEqual(fetchCalls.some((c) => c.path.endsWith("/target")), false);
    assert.ok(els.get("#update-error-text").textContent.includes(capability.reason || "不支持自动安装"));
    if (capability.error_code) assert.ok(els.get("#update-error-text").textContent.includes(capability.error_code));
  }
});

test("目标解析：结构化错误、旧响应与HTTP错误保留文案和错误码，重试重新解析", async () => {
  const failures = [
    { ok: false, error: "<img src=x onerror=alert(1)>", error_code: "target_expired" },
    { ok: false, error: "旧后端解析失败" },
    { __rawResponse: true, resp: { ok: false, status: 409, json: async () => ({ error: "目标已失效", error_code: "snapshot_expired" }) } },
  ];
  for (const failure of failures) {
    reset();
    enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
    enqueue(SELF_UPDATE_PATH, UPDATE_CAPABILITY, UPDATE_CAPABILITY);
    enqueue(`${SELF_UPDATE_PATH}/target`, failure, updateTarget("fresh"));
    await global.checkUpdate();
    global.openUpdateModal();
    await tick(0);
    assert.strictEqual(els.get("#update-install-btn").disabled, true);
    const body = failure.__rawResponse ? await failure.resp.json() : failure;
    assert.ok(els.get("#update-error-text").textContent.includes(body.error));
    if (body.error_code) assert.ok(els.get("#update-error-text").textContent.includes(body.error_code));
    assert.strictEqual(els.get("#update-error-text").innerHTML, "");
    await els.get("#update-retry-btn").dispatch("click");
    await tick(0);
    assert.strictEqual(els.get("#update-install-btn").disabled, false);
    assert.strictEqual(fetchCalls.filter((c) => c.path.endsWith("/target")).length, 2);
    assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 0);
  }
});

test("弹窗关闭/重开：迟到目标不能覆盖新快照或恢复已关闭安装按钮", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  enqueue(SELF_UPDATE_PATH, UPDATE_CAPABILITY, UPDATE_CAPABILITY);
  const old = deferredUpdateResponse();
  enqueue(`${SELF_UPDATE_PATH}/target`, old.response, updateTarget("fresh"));
  await global.checkUpdate();
  global.openUpdateModal();
  await tick(0);
  global.closeUpdateModal();
  assert.strictEqual(els.get("#update-install-btn").disabled, true);
  global.openUpdateModal();
  await tick(0);
  old.resolve(updateTarget("stale"));
  await tick(0);
  enqueue(SELF_UPDATE_PATH, updateJob("running"));
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, updateJob("running"));
  await Promise.all([global.startSelfUpdate(), global.startSelfUpdate()]);
  const posts = fetchCalls.filter((c) => c.method === "POST");
  assert.strictEqual(posts.length, 1);
  assert.deepStrictEqual(JSON.parse(posts[0].body), { target_id: "fresh", confirm: true });
});

test("startSelfUpdate：一次确认提交一个POST，启动进度且持久化任务，双击不重复", async () => {
  await readySelfUpdate();
  enqueue(SELF_UPDATE_PATH, updateJob("running"));
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, updateJob("running"));
  await Promise.all([global.startSelfUpdate(), global.startSelfUpdate()]);
  await tick(0);
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 1);
  assert.strictEqual(els.get("#update-modal-progress").hidden, false);
  assert.ok(els.get("#update-progress-phase").textContent.includes("Gitee"));
  assert.strictEqual(els.get("#update-progress-bar").style.width, "50%");
  assert.strictEqual(localStore.get("fnmusic_self_update_job_id"), "job-1");
  assert.strictEqual(localStore.has("fnmusic_self_update_pending"), false);
});

test("任务失败：禁用旧快照，重试只解析新目标，需再确认才安装", async () => {
  await readySelfUpdate("old");
  enqueue(SELF_UPDATE_PATH, updateJob("running"));
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, updateJob("failed", { message: "所有下载源均失败", error_code: "download_failed" }));
  await global.startSelfUpdate();
  await tick(0);
  assert.ok(els.get("#update-error-text").textContent.includes("download_failed"));
  assert.strictEqual(els.get("#update-install-btn").disabled, true);
  await global.startSelfUpdate();
  enqueue(SELF_UPDATE_PATH, UPDATE_CAPABILITY);
  enqueue(`${SELF_UPDATE_PATH}/target`, updateTarget("fresh"));
  await els.get("#update-retry-btn").dispatch("click");
  await tick(0);
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 1);
  enqueue(SELF_UPDATE_PATH, updateJob("running"));
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, updateJob("running"));
  await global.startSelfUpdate();
  assert.strictEqual(JSON.parse(fetchCalls.filter((c) => c.method === "POST")[1].body).target_id, "fresh");
});

test("unknown：保存任务，重开与刷新状态不解析目标、不盲目重装", async () => {
  enqueue(SELF_UPDATE_PATH, updateJob("unknown", { message: "请核实应用中心" }));
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, updateJob("unknown"), updateJob("unknown"), updateJob("unknown"));
  await global.checkActiveSelfUpdateJob();
  await tick(0);
  assert.strictEqual(els.get("#update-modal").hidden, false);
  assert.strictEqual(localStore.get("fnmusic_self_update_job_id"), "job-1");
  assert.ok(els.get("#update-error-text").textContent.includes("安装结果待确认"));
  global.closeUpdateModal();
  global.openUpdateModal();
  await tick(0);
  await els.get("#update-retry-btn").dispatch("click");
  await tick(0);
  await global.startSelfUpdate();
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST" || c.path.endsWith("/target")).length, 0);
});

test("刷新恢复：无新版本也可从本地任务号恢复，重启断连保留任务", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", { ok: true, has_update: false });
  await global.checkUpdate();
  localStore.set("fnmusic_self_update_job_id", "job-1");
  enqueue(SELF_UPDATE_PATH, new Error("服务重启"));
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, new Error("服务重启"));
  await global.checkActiveSelfUpdateJob();
  await tick(0);
  assert.strictEqual(els.get("#update-modal").hidden, false);
  assert.strictEqual(localStore.get("fnmusic_self_update_job_id"), "job-1");
  assert.ok(els.get("#update-progress-phase").textContent.includes("等待服务恢复"));
  assert.strictEqual(els.get("#update-install-btn").disabled, true);
});

test("提交断连：持久化待确认标记，刷新无任务仍不自动重发POST", async () => {
  await readySelfUpdate();
  enqueue(SELF_UPDATE_PATH, new Error("提交时断连"));
  await global.startSelfUpdate();
  assert.strictEqual(localStore.get("fnmusic_self_update_pending"), "1");
  enqueue(SELF_UPDATE_PATH, UPDATE_CAPABILITY);
  await global.checkActiveSelfUpdateJob();
  await global.startSelfUpdate();
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 1);
  assert.ok(els.get("#update-error-text").textContent.includes("结果待确认"));
});

test("历史已完成任务：无本地恢复标记时不重复恢复，不触发循环刷新", async () => {
  enqueue(SELF_UPDATE_PATH, updateJob("completed"));
  await global.checkActiveSelfUpdateJob();
  assert.strictEqual(els.get("#update-modal").hidden, true);
  assert.strictEqual(fetchCalls.some((c) => c.path.includes("/jobs/")), false);
  assert.strictEqual(localStore.has("fnmusic_self_update_job_id"), false);
});

test("恢复任务迟到：用户关闭后只后台跟踪，不重新打开弹窗", async () => {
  const pending = deferredUpdateResponse();
  enqueue(SELF_UPDATE_PATH, pending.response);
  const recovery = global.checkActiveSelfUpdateJob();
  global.closeUpdateModal();
  enqueue(`${SELF_UPDATE_PATH}/jobs/job-1`, updateJob("unknown"));
  pending.resolve(updateJob("running"));
  await recovery;
  await tick(0);
  assert.strictEqual(els.get("#update-modal").hidden, true);
  assert.strictEqual(localStore.get("fnmusic_self_update_job_id"), "job-1");
  assert.strictEqual(els.get("#update-install-btn").disabled, true);
});

test("POST明确拒绝：保留错误码、废弃旧快照，重新检查不直接重新安装", async () => {
  await readySelfUpdate("expired");
  enqueue(SELF_UPDATE_PATH, { __rawResponse: true, resp: {
    ok: false, status: 409, json: async () => ({ ok: false, error: "安装目标快照已过期", error_code: "TARGET_EXPIRED" }),
  } });
  await global.startSelfUpdate();
  assert.ok(els.get("#update-error-text").textContent.includes("TARGET_EXPIRED"));
  assert.strictEqual(localStore.has("fnmusic_self_update_pending"), false);
  assert.strictEqual(els.get("#update-install-btn").disabled, true);
  enqueue(SELF_UPDATE_PATH, UPDATE_CAPABILITY);
  enqueue(`${SELF_UPDATE_PATH}/target`, updateTarget("fresh"));
  await els.get("#update-retry-btn").dispatch("click");
  await tick(0);
  assert.strictEqual(els.get("#update-install-btn").disabled, false);
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 1);
});

test("nav-dot 点击直接弹出更新弹窗并阻止冒泡", async () => {
  enqueue("/app/fnmusic-ext/api/update-check", UPDATE_PAYLOAD);
  const dot = stubEl();
  qsaRegistry.set(".nav-dot", [dot]);
  await global.checkUpdate();
  let stopped = false;
  await dot.dispatch("click", { stopPropagation: () => { stopped = true; } });
  assert.strictEqual(stopped, true);
  assert.strictEqual(els.get("#update-modal").hidden, false);
});

const CLEANUP_PATH = "/app/fnmusic-ext/api/maintenance/cleanup";
const cleanupResponse = (status, extra = {}) => ({ ok: true, job: {
  id: "cleanup-1", status, phase: "scan", scanned: 10, removed: 2,
  bytes: 1024, skipped: 8, errors: [], details: [], ...extra,
} });

test("清理 Beta：默认取消焦点，按钮/Escape/遮罩取消均不请求；卡片内点击不取消", () => {
  global.openCleanupModal();
  assert.strictEqual(document.activeElement, els.get("#cleanup-cancel-btn"));
  window.dispatch("keydown", { key: "Tab", preventDefault() {} });
  assert.strictEqual(document.activeElement, els.get("#cleanup-confirm-btn"));
  window.dispatch("keydown", { key: "Tab", preventDefault() {} });
  assert.strictEqual(document.activeElement, els.get("#cleanup-cancel-btn"));
  els.get("#cleanup-cancel-btn").dispatch("click");
  assert.strictEqual(els.get("#cleanup-modal").hidden, true);
  assert.strictEqual(document.activeElement, els.get("#cleanup-open-btn"));
  global.openCleanupModal();
  window.dispatch("keydown", { key: "Escape", preventDefault() {} });
  assert.strictEqual(els.get("#cleanup-modal").hidden, true);
  global.openCleanupModal();
  const mask = els.get("#cleanup-modal");
  mask.dispatch("click", { target: {}, currentTarget: mask });
  assert.strictEqual(mask.hidden, false);
  mask.dispatch("click", { target: mask, currentTarget: mask });
  assert.strictEqual(mask.hidden, true);
  assert.strictEqual(fetchCalls.length, 0);
});

test("清理 Beta：确认 POST，双击及重复点击只展示同任务，GET 轮询进度至完成，详情安全输出", async () => {
  enqueue(CLEANUP_PATH, cleanupResponse("running"));
  global.openCleanupModal();
  const first = global.startCleanup();
  await global.startCleanup();
  await first;
  const post = fetchCalls.filter((c) => c.method === "POST");
  assert.strictEqual(post.length, 1);
  assert.deepStrictEqual(JSON.parse(post[0].body), { confirm_beta: true });
  assert.ok(els.get("#cleanup-status").textContent.includes("清理中"));
  assert.ok(els.get("#cleanup-status").textContent.includes("已扫描 10"));
  enqueue(CLEANUP_PATH + "/cleanup-1", cleanupResponse("running", { scanned: 20 }));
  global.openCleanupModal();
  await tick(5);
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 1);
  assert.strictEqual(els.get("#cleanup-modal").hidden, true);
  assert.ok(els.get("#cleanup-status").textContent.includes("已扫描 20"));
  const attack = '<img src=x onerror="alert(1)">';
  enqueue(CLEANUP_PATH + "/cleanup-1", cleanupResponse("completed", {
    details: [attack, { path: attack }], errors: [attack],
  }));
  await tick(1100); // 真正触发自动 GET 轮询
  assert.ok(els.get("#cleanup-status").textContent.includes("清理完成"));
  assert.ok(els.get("#cleanup-status").textContent.includes("1.0 KB"));
  assert.ok(els.get("#cleanup-details").textContent.includes(attack));
  assert.strictEqual(els.get("#cleanup-details").innerHTML, "");
  assert.strictEqual(els.get("#cleanup-details").hidden, false);
  const count = fetchCalls.filter((c) => c.path.startsWith(CLEANUP_PATH)).length;
  await tick(1100);
  assert.strictEqual(fetchCalls.filter((c) => c.path.startsWith(CLEANUP_PATH)).length, count); // terminal 状态停表
});

test("清理 Beta：释放空间按 KB/MB/GB 友好显示", () => {
  assert.strictEqual(global.formatCleanupBytes(512), "0.5 KB");
  assert.strictEqual(global.formatCleanupBytes(1024 * 1024), "1.0 MB");
  assert.strictEqual(global.formatCleanupBytes(33996008), "32.4 MB");
  assert.strictEqual(global.formatCleanupBytes(1024 * 1024 * 1024), "1.0 GB");
  const friendlyJob = cleanupResponse("completed", {
    bytes: 33996008,
    categories: { temporary: { scanned: 2, removed: 2, bytes: 33996008, skipped: 0 } },
  }).job;
  assert.strictEqual(friendlyJob.bytes, 33996008);
  global.renderCleanupJob(friendlyJob);
  assert.ok(
    els.get("#cleanup-status").textContent.includes("32.4 MB"),
    els.get("#cleanup-status").textContent
  );
  assert.ok(els.get("#cleanup-details").textContent.includes("temporary：扫描 2，删除 2，释放 32.4 MB，跳过 0"));
});

test("清理 Beta：查询失败保留任务，重试只 GET，failed 停止轮询", async () => {
  enqueue(CLEANUP_PATH, cleanupResponse("running"));
  global.openCleanupModal();
  await global.startCleanup();
  enqueue(CLEANUP_PATH + "/cleanup-1", new Error("离线"));
  await global.pollCleanupJob();
  assert.ok(els.get("#cleanup-status").textContent.includes("查询失败"));
  enqueue(CLEANUP_PATH + "/cleanup-1", cleanupResponse("failed", { errors: ["无权限"] }));
  global.openCleanupModal();
  await tick(5);
  assert.ok(els.get("#cleanup-status").textContent.includes("清理失败"));
  assert.ok(els.get("#cleanup-details").textContent.includes("无权限"));
  assert.strictEqual(fetchCalls.filter((c) => c.method === "POST").length, 1);
  const count = fetchCalls.filter((c) => c.path.startsWith(CLEANUP_PATH)).length;
  await tick(1100);
  assert.strictEqual(fetchCalls.filter((c) => c.path.startsWith(CLEANUP_PATH)).length, count);
});

test("清理 Beta：501 直连错误可见；取消后确认无效；无效响应不启动轮询", async () => {
  enqueue(CLEANUP_PATH, { __rawResponse: true, resp: {
    ok: false, status: 501, json: async () => ({ detail: "直连模式不支持清理垃圾文件" }),
  } });
  global.openCleanupModal();
  await global.startCleanup();
  assert.ok(els.get("#cleanup-status").textContent.includes("直连模式不支持"));
  global.openCleanupModal();
  global.closeCleanupModal();
  await global.startCleanup();
  assert.strictEqual(fetchCalls.length, 1);
  enqueue(CLEANUP_PATH, { ok: true });
  global.openCleanupModal();
  await global.startCleanup();
  assert.ok(els.get("#cleanup-status").textContent.includes("响应格式无效"));
});

test("loadStatus：概览进程含 lxserver，不可达透出 healthz 详情并转义", async () => {
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t",
    current_provider: "lxmusic",
    processes: {
      musicdl: { state: "STOPPED", detail: "" },
      lxserver: { state: "FATAL", detail: "" },
      lxmusic: { state: "RUNNING", detail: "" },
      webui: { state: "RUNNING", detail: "" },
    },
    services: {
      lxmusic: { reachable: false, detail: "lxserver unreachable <script>alert(1)</script>" },
    },
    lx_source: null,
    previews: {},
  });
  await global.loadStatus();
  const procHtml = els.get("#ov-processes").innerHTML;
  assert.ok(procHtml.includes("lxserver"), "进程概览应包含 lxserver 标签");
  assert.ok(procHtml.includes("FATAL"));
  const svcHtml = els.get("#ov-services").innerHTML;
  assert.ok(svcHtml.includes("不可达"), "不可达状态应显示");
  assert.ok(svcHtml.includes("lxserver unreachable"), "healthz 失败详情应透出，便于定位底层进程故障");
  assert.ok(!svcHtml.includes("<script>"), "错误详情必须 HTML 转义");
  assert.ok(svcHtml.includes("&lt;script&gt;"));
});

test("loadStatus：刷新失败清除概览旧健康状态，恢复后重绘", async () => {
  reset();
  const status = {
    version: "t", current_provider: "lxmusic",
    processes: { lxserver: { state: "RUNNING" }, lxmusic: { state: "RUNNING" } },
    services: { lxmusic: { reachable: true } },
    lx_source: { state: "ready", sources: [{ name: "旧就绪源", status: "success" }] },
  };
  enqueue("/app/fnmusic-ext/api/status", status);
  await global.loadStatus();
  const selectors = ["#ov-provider-body", "#ov-processes", "#ov-services", "#ov-lx"];
  const healthy = selectors.map((sel) => els.get(sel).innerHTML);
  assert.ok(els.get("#ov-processes").innerHTML.includes('dot ok'));
  assert.ok(els.get("#ov-services").innerHTML.includes("正常"));
  assert.ok(els.get("#ov-lx").innerHTML.includes("运行就绪"));
  assert.strictEqual(els.get("#ov-lx-card").hidden, false);
  enqueue("/app/fnmusic-ext/api/status", new Error("状态请求失败 <script>bad</script>"));
  await global.loadStatus();
  // 最小 DOM 桩的 textContent 不会联动 innerHTML；当前音源用 textContent 安全替换。
  assert.strictEqual(els.get("#ov-provider-body").textContent, "状态加载失败：状态请求失败 <script>bad</script>");
  for (const sel of selectors.slice(1)) {
    const html = els.get(sel).innerHTML;
    assert.ok(!html.includes('dot ok'), sel + " 不可保留绿色");
    assert.ok(!html.includes("RUNNING"), sel + " 不可保留旧进程状态");
    assert.ok(!html.includes("运行就绪"), sel + " 不可保留旧源状态");
    assert.ok(!html.includes("就绪 1"), sel + " 不可保留旧统计");
    assert.ok(!html.includes("<script>"), sel + " 错误不可注入 HTML");
    assert.ok(/未知|获取失败|加载失败/.test(html + els.get(sel).textContent), sel);
  }
  assert.strictEqual(els.get("#ov-lx-card").hidden, false);
  assert.ok(!els.get("#ov-lx").innerHTML.includes("旧就绪源"));
  enqueue("/app/fnmusic-ext/api/status", status);
  await global.loadStatus();
  assert.deepStrictEqual(selectors.map((sel) => els.get(sel).innerHTML), healthy);
});

test("loadStatus：首次请求失败也显示未知，保留未启用洛雪卡片的隐藏状态", async () => {
  reset();
  els.get("#ov-lx-card").hidden = true;
  enqueue("/app/fnmusic-ext/api/status", new Error("网络中断"));
  await global.loadStatus();
  for (const sel of ["#ov-processes", "#ov-services", "#ov-lx"]) {
    const html = els.get(sel).innerHTML;
    assert.ok(/未知|获取失败/.test(html), sel);
    assert.ok(!html.includes('dot ok'), sel);
  }
  assert.strictEqual(els.get("#ov-lx-card").hidden, true);
});

test("loadStatus：洛雪六态与统计、逐源错误原值安全展示", async () => {
  for (const [state, label] of Object.entries({ unconfigured: "未配置", loading: "初始化中", ready: "可用",
    degraded: "部分可用", failed: "全部失败", unavailable: "服务不可用" })) {
    reset();
    enqueue("/app/fnmusic-ext/api/status", { version: "t", current_provider: "lxmusic", processes: {}, services: {},
      lx_source: { state, ready_count: 1, failed_count: 2, pending_count: 3, sources: [
        { name: "<b>源</b>", status: "failed", error: "<script>bad</script>" },
        { name: "unknown", status: "<img src=x>" },
      ] } });
    await global.loadStatus();
    const html = els.get("#ov-lx").innerHTML;
    assert.ok(html.includes(label));
    assert.ok(html.includes("就绪 1 · 失败 2 · 待定 3"));
    assert.ok(html.includes("&lt;b&gt;源&lt;/b&gt;"));
    assert.ok(html.includes("运行失败：&lt;script&gt;bad&lt;/script&gt;"));
    assert.ok(html.includes("&lt;img src=x&gt;"));
    assert.ok(!html.includes("<script>"));
    assert.ok(!html.includes("<img src=x>"));
  }
});

test("loadStatus：洛雪卡片源信息与错误文本转义", async () => {
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t",
    current_provider: "lxmusic",
    processes: {},
    services: {},
    previews: {},
    lx_source: {
      initialized: true,
      sources: [],
      source: { name: "<b>evil</b>", version: "1.0", platforms: { kw: {} } },
      last_error: "<img src=x onerror=alert(1)>",
    },
  });
  await global.loadStatus();
  const lxHtml = els.get("#ov-lx").innerHTML;
  assert.ok(!lxHtml.includes("<img src=x"), "last_error 必须转义");
  assert.ok(lxHtml.includes("&lt;img"));
  assert.ok(!lxHtml.includes("<b>evil</b>"), "源名称必须转义");
  assert.ok(lxHtml.includes("&lt;b&gt;evil&lt;/b&gt;"));
});

/* ------------------------------------------------ 主题 / 设置 -------------- */
const themeBootSrc = fs.readFileSync(path.join(__dirname, "static", "theme-boot.js"), "utf8");

// 每例完整加载生产 app.js 到独立页面，避免主题偏好、媒体/宿主监听器污染既有用例。
// 仅以同名函数桩替换 SDK 加载边界，不改主题实现；其余启动流程照常执行。
async function themeHarness(options = {}) {
  const elements = new Map();
  const get = (sel) => {
    if (!elements.has(sel)) elements.set(sel, stubEl());
    return elements.get(sel);
  };
  const appliedThemes = [];
  const root = { dataset: new Proxy({}, { set(target, key, value) {
    if (key === "theme") appliedThemes.push(value);
    target[key] = value;
    return true;
  } }) };
  const radios = ["auto", "light", "dark"].map((value) => Object.assign(stubEl(), { value }));
  const pages = ["overview", "settings", "llm", "tee"].map((page) =>
    Object.assign(stubEl(), { id: "page-" + page }));
  const nav = ["settings", "settings", "llm", "tee"].map((page) =>
    Object.assign(stubEl(), { dataset: { page } }));
  const media = Object.assign(stubEl(), { matches: !!options.dark });
  const saved = new Map(options.saved == null ? [] : [["fnmusic-theme", options.saved]]);
  if (options.hostSaved != null) saved.set("fnmusic-host-theme", options.hostSaved);
  const storage = {
    getItem(key) { if (options.blockStorage) throw new Error("storage denied"); return saved.get(key) ?? null; },
    setItem(key, value) { if (options.blockStorage) throw new Error("storage denied"); saved.set(key, value); },
    removeItem(key) { if (options.blockStorage) throw new Error("storage denied"); saved.delete(key); },
  };
  const win = Object.assign(stubEl(), {
    location: { pathname: options.pathname || "/" }, localStorage: storage,
    matchMedia: options.noMedia ? undefined : () => media,
  });
  const calls = [];
  const context = vm.createContext({
    window: win,
    document: {
      documentElement: root,
      querySelector: get,
      querySelectorAll(sel) {
        return ({ "input[name=theme]": radios, ".page": pages, "[data-page]": nav })[sel] || [];
      },
    },
    fetch: async (url, request = {}) => {
      calls.push({ url, ...request });
      return { ok: true, json: async () => defaults.get(url) || { ok: true } };
    },
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    __sdk: options.sdk || false, __sdkCalls: 0,
  });
  vm.runInContext(themeBootSrc, context, { filename: "theme-boot.js" });
  const initialTheme = root.dataset.theme;
  vm.runInContext(src + '\nasync function loadTrimSdk() { __sdkCalls++; return __sdk; }', context, { filename: "app.js" });
  await tick(0);
  return { context, root, initialTheme, appliedThemes, radios, media, saved, win, calls, elements, pages, nav };
}

function themeSelected(h) {
  return h.radios.filter((el) => el.checked).map((el) => el.value);
}

function changeTheme(h, value) {
  h.radios.forEach((el) => { el.checked = el.value === value; });
  h.radios.find((el) => el.checked).dispatch("change");
}

test("首屏主题：偏好优先，非法/缺省/存储禁用回退系统，无媒体查询默认浅色", async () => {
  for (const [options, expected, selected] of [
    [{ dark: true }, "dark", "auto"],
    [{ dark: false }, "light", "auto"],
    [{ saved: "light", dark: true }, "light", "light"],
    [{ saved: "dark", dark: false }, "dark", "dark"],
    [{ saved: "invalid", dark: true }, "dark", "auto"],
    [{ saved: "auto", dark: true }, "dark", "auto"],
    [{ blockStorage: true, dark: true }, "dark", "auto"],
    [{ noMedia: true }, "light", "auto"],
  ]) {
    const h = await themeHarness(options);
    assert.strictEqual(h.initialTheme, expected, "样式表前已写入正确主题");
    assert.strictEqual(h.root.dataset.theme, expected, "app 初始化与首屏引导一致");
    assert.deepStrictEqual(themeSelected(h), [selected]);
    assert.strictEqual(h.context.__sdkCalls, 0, "直连不加载宿主 SDK");
  }
});

test("设置主题：立即生效、持久化/恢复 auto，不标脏、不写业务配置", async () => {
  const h = await themeHarness();
  const configBefore = JSON.stringify(h.context.collectConfig());
  for (const value of ["dark", "light"]) {
    changeTheme(h, value);
    assert.strictEqual(h.root.dataset.theme, value);
    assert.strictEqual(h.saved.get("fnmusic-theme"), value);
    assert.deepStrictEqual(themeSelected(h), [value]);
    const reloaded = await themeHarness({ saved: h.saved.get("fnmusic-theme"), dark: value !== "dark" });
    assert.strictEqual(reloaded.initialTheme, value);
  }
  changeTheme(h, "auto");
  assert.strictEqual(h.saved.has("fnmusic-theme"), false);
  h.media.matches = true;
  h.media.dispatch("change");
  assert.strictEqual(h.root.dataset.theme, "dark");
  assert.deepStrictEqual(themeSelected(h), ["auto"]);
  assert.strictEqual(JSON.stringify(h.context.collectConfig()), configBefore);
  assert.strictEqual(h.elements.get("#save-bar").classList.contains("show"), false);
  h.win.dispatch("beforeunload", { preventDefault() { assert.fail("主题不应产生未保存警告"); } });
  assert.ok(h.calls.every((call) => !call.method || call.method === "GET"));
  h.context.markDirty("已编辑业务配置");
  changeTheme(h, "dark");
  assert.strictEqual(h.elements.get("#save-bar").classList.contains("show"), true, "不清除既有脏标记");
});

test("主题：存储拒绝写入仍在本次页面生效，手动偏好不受系统切换影响", async () => {
  const h = await themeHarness({ blockStorage: true });
  changeTheme(h, "dark");
  h.media.dispatch("change");
  assert.strictEqual(h.root.dataset.theme, "dark");
  changeTheme(h, "light");
  h.media.matches = true;
  h.media.dispatch("change");
  assert.strictEqual(h.root.dataset.theme, "light");
  changeTheme(h, "auto");
  assert.strictEqual(h.root.dataset.theme, "dark");
});

test("设置导航：桌面和移动入口切换同一页面，不破坏 LLM/储存导航", async () => {
  const h = await themeHarness();
  for (const button of h.nav.slice(0, 2)) {
    h.context.switchPage("tee");
    button.dispatch("click");
    assert.deepStrictEqual(h.pages.filter((el) => el.classList.contains("active")).map((el) => el.id), ["page-settings"]);
    assert.ok(h.nav.slice(0, 2).every((el) => el.classList.contains("active")));
    assert.strictEqual(h.elements.get("#nav-storage-title").classList.contains("active"), false);
    h.context.switchPage("llm");
    assert.strictEqual(h.pages.find((el) => el.id === "page-llm").classList.contains("active"), true);
  }
});

test("宿主主题：初值、os/theme 动态切换优先系统，手动偏好优先宿主", async () => {
  let notify;
  const h = await themeHarness({
    pathname: "/app/fnmusic-ext/", dark: false,
    sdk: {
      isWeb: true, isStandaloneWeb: false,
      getPlatformConfig: async () => ({ theme: "dark" }),
      $on: async (name, fn) => { assert.strictEqual(name, "os/theme"); notify = fn; },
    },
  });
  assert.strictEqual(h.initialTheme, "light");
  assert.strictEqual(h.root.dataset.theme, "dark");
  assert.deepStrictEqual(themeSelected(h), ["auto"]);
  h.media.dispatch("change");
  assert.strictEqual(h.root.dataset.theme, "dark");
  notify("light");
  assert.strictEqual(h.root.dataset.theme, "light");
  changeTheme(h, "dark");
  notify("light");
  assert.strictEqual(h.root.dataset.theme, "dark");
  changeTheme(h, "auto");
  assert.strictEqual(h.root.dataset.theme, "light");
  h.media.matches = true;
  notify("invalid");
  assert.strictEqual(h.root.dataset.theme, "dark", "未知宿主主题回退媒体查询");
});

test("宿主主题：刷新沿用缓存直到异步校正，直连和手动选择不受缓存影响", async () => {
  let notify;
  const sdk = {
    isWeb: true,
    getPlatformConfig: async () => ({ theme: "dark" }),
    $on: async (_, fn) => { notify = fn; },
  };
  const first = await themeHarness({ pathname: "/app/fnmusic-ext/", sdk });
  assert.strictEqual(first.saved.get("fnmusic-host-theme"), "dark");
  let resolveConfig;
  const reloaded = await themeHarness({
    pathname: "/app/fnmusic-ext/", hostSaved: first.saved.get("fnmusic-host-theme"),
    sdk: { getPlatformConfig: () => new Promise((resolve) => { resolveConfig = resolve; }) },
  });
  assert.strictEqual(reloaded.initialTheme, "dark");
  assert.ok(reloaded.appliedThemes.every((value) => value === "dark"), "SDK 返回前不能切回设备浅色");
  resolveConfig({ theme: "light" });
  await tick(0);
  assert.strictEqual(reloaded.root.dataset.theme, "light");
  assert.strictEqual(reloaded.saved.get("fnmusic-host-theme"), "light");
  notify("light");
  assert.strictEqual(first.saved.get("fnmusic-host-theme"), "light");
  notify("invalid");
  assert.strictEqual(first.saved.has("fnmusic-host-theme"), false);
  for (const options of [
    { hostSaved: "dark" },
    { pathname: "/app/fnmusic-ext/", hostSaved: "dark", saved: "light", sdk },
    { pathname: "/app/fnmusic-ext/", hostSaved: "invalid" },
  ]) {
    const h = await themeHarness(options);
    assert.strictEqual(h.initialTheme, "light");
    assert.strictEqual(h.root.dataset.theme, "light");
  }
});

test("宿主主题：缓存失效或宿主不可用时清缓存并回退系统，存储禁用不阻断", async () => {
  for (const sdk of [false, {},
    { getPlatformConfig: async () => { throw new Error("no host"); } },
    { getPlatformConfig: async () => ({ theme: "invalid" }) },
  ]) {
    const h = await themeHarness({ pathname: "/app/fnmusic-ext/", hostSaved: "dark", sdk });
    assert.strictEqual(h.initialTheme, "dark");
    assert.strictEqual(h.root.dataset.theme, "light");
    assert.strictEqual(h.saved.has("fnmusic-host-theme"), false);
    h.media.matches = true;
    h.media.dispatch("change");
    assert.strictEqual(h.root.dataset.theme, "dark");
  }
  const h = await themeHarness({ pathname: "/app/fnmusic-ext/", blockStorage: true,
    sdk: { getPlatformConfig: async () => ({ theme: "dark" }) } });
  assert.strictEqual(h.root.dataset.theme, "dark");
});

test("宿主主题：移动嵌入与独立 Web 可读取 os.theme，但不订阅 Web 宿主事件", async () => {
  for (const flags of [{ isWeb: false }, { isWeb: true, isStandaloneWeb: true }]) {
    const h = await themeHarness({
      pathname: "/app/fnmusic-ext/",
      sdk: { ...flags, getPlatformConfig: async () => ({ os: { theme: "dark" } }),
        $on() { assert.fail("非 Web 宿主不应订阅事件"); } },
    });
    assert.strictEqual(h.root.dataset.theme, "dark");
  }
});

test("宿主主题：SDK/配置/事件不可用均不阻断业务配置与系统主题", async () => {
  for (const sdk of [false, {},
    { isWeb: true, getPlatformConfig: async () => { throw new Error("no bridge"); },
      $on: async () => { throw new Error("no event bridge"); } },
    { isWeb: true, getPlatformConfig: async () => ({ theme: "invalid" }) },
  ]) {
    const h = await themeHarness({ pathname: "/app/fnmusic-ext/", sdk, dark: true });
    assert.strictEqual(h.root.dataset.theme, "dark");
    h.media.matches = false;
    h.media.dispatch("change");
    assert.strictEqual(h.root.dataset.theme, "light");
    assert.strictEqual(h.elements.get("#liked-size").value, "20", "LLM 配置照常回填");
    assert.ok(h.calls.some((call) => call.url.endsWith("/api/status")));
  }
});

test("宿主主题：异步初值未返回不阻塞配置加载，返回后仍尊重期间选择的手动偏好", async () => {
  let resolveConfig;
  const h = await themeHarness({
    pathname: "/app/fnmusic-ext/",
    sdk: { getPlatformConfig: () => new Promise((resolve) => { resolveConfig = resolve; }) },
  });
  assert.strictEqual(h.elements.get("#liked-size").value, "20");
  assert.ok(h.calls.some((call) => call.url.endsWith("/api/status")));
  changeTheme(h, "light");
  resolveConfig({ theme: "dark" });
  await tick(0);
  assert.strictEqual(h.root.dataset.theme, "light");
  changeTheme(h, "auto");
  assert.strictEqual(h.root.dataset.theme, "dark");
});

/* ---------------------------------------------- 公共歌单：搜索/加载剩余/名称 -- */
test("公共歌单搜索：关键词走 channel=search 并渲染搜索文案与清除按钮", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/public-playlists/", {
    ok: true,
    items: [{ id: 7108, name: "华语速爆新歌", cover_url: "", track_count: 30, author: "网易" }],
    total: 57, has_more: true,
  });
  vm.runInThisContext(`
    publicState.provider = "musicbox"; publicState.source = "netease";
    publicState.channel = "top"; publicState.keyword = "华语"; publicState.page = 1;
  `);
  await global.loadPublicList();
  const call = fetchCalls.find((c) => c.path === "/app/fnmusic-ext/api/public-playlists/");
  assert.ok(call, "应请求公共歌单列表");
  assert.ok(call.url.includes("channel=search"), "搜索走 channel=search");
  assert.ok(call.url.includes("keyword=" + encodeURIComponent("华语")));
  assert.ok(els.get("#public-list").innerHTML.includes("华语速爆新歌"));
  assert.ok(els.get("#public-note").textContent.includes("搜索"), "提示应区分搜索模式");
  assert.strictEqual(els.get("#public-search-clear").hidden, false);
  assert.strictEqual(els.get("#public-category").hidden, true, "搜索时隐藏分类选择");
  assert.strictEqual(els.get("#public-load-rest").hidden, false, "搜索结果也可加载剩余");
});

test("公共歌单搜索：清除关键词后回到普通浏览 channel", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/public-playlists/", { ok: true, items: [], total: 0, has_more: false });
  vm.runInThisContext(`
    publicState.provider = "musicbox"; publicState.source = "netease";
    publicState.channel = "top"; publicState.keyword = "华语";
    $("#public-keyword").value = "华语";
  `);
  await global.clearPublicSearch();
  const call = fetchCalls.find((c) => c.path === "/app/fnmusic-ext/api/public-playlists/");
  assert.ok(call.url.includes("channel=top"));
  assert.ok(!call.url.includes("keyword=" + encodeURIComponent("华语")));
  assert.strictEqual(els.get("#public-search-clear").hidden, true);
  assert.strictEqual(vm.runInThisContext("publicState.keyword"), "");
});

test("公共歌单：请求期间切换关键词，过期响应不覆盖新结果", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/public-playlists/", {
    ok: true, items: [{ id: 1, name: "旧关键词结果" }], has_more: false, total: 1,
  });
  enqueue("/app/fnmusic-ext/api/public-playlists/", {
    ok: true, items: [{ id: 2, name: "新关键词结果" }], has_more: false, total: 1,
  });
  vm.runInThisContext(`
    publicState.provider = "musicbox"; publicState.source = "netease";
    publicState.channel = "top"; publicState.page = 1; publicState.keyword = "旧";
  `);
  const first = global.loadPublicList();
  vm.runInThisContext('publicState.keyword = "新"; publicState.page = 1;');
  const second = global.loadPublicList();
  await Promise.all([first, second]);
  const html = els.get("#public-list").innerHTML;
  assert.ok(html.includes("新关键词结果"));
  assert.ok(!html.includes("旧关键词结果"), "过期响应必须被丢弃");
});

test("加载剩余歌单：逐页追加去重，上游重复页判停", async () => {
  reset();
  vm.runInThisContext(`
    publicState.provider = "musicbox"; publicState.source = "netease";
    publicState.channel = "top"; publicState.keyword = ""; publicState.page = 1;
    publicState.items = []; publicState.hasMore = true;
  `);
  const page = (names, hasMore) => ({
    ok: true, items: names.map((nm) => ({ id: nm, name: nm })), total: 99, has_more: hasMore,
  });
  enqueue("/app/fnmusic-ext/api/public-playlists/", page(["歌单甲", "歌单乙"], true));
  await global.loadPublicList();
  enqueue("/app/fnmusic-ext/api/public-playlists/", page(["歌单丙"], true));
  enqueue("/app/fnmusic-ext/api/public-playlists/", page(["歌单丙"], true)); // 上游卡住：整页重复
  await global.loadPublicRest();
  const html = els.get("#public-list").innerHTML;
  assert.ok(html.includes("歌单甲") && html.includes("歌单乙") && html.includes("歌单丙"), "三页内容都应保留");
  assert.deepStrictEqual(vm.runInThisContext("publicState.items.map((it) => it.id)"),
    ["歌单甲", "歌单乙", "歌单丙"], "重复页的歌单不重复追加");
  assert.ok(els.get("#public-note").textContent.includes("不再返回新歌单"));
  assert.strictEqual(els.get("#public-load-rest").hidden, true, "判停后不再提供继续加载");
  assert.strictEqual(vm.runInThisContext("publicState.page"), 3);
});

test("已选歌单：配置回填只有身份字段时按状态显示，详情补齐后显示名称", async () => {
  reset();
  vm.runInThisContext(`
    publicSelection = [{ provider: "musicbox", source: "netease", kind: "playlist", id: "7108" }];
    $("#public-playlists-browser").hidden = false;
    renderPublicSelected();
  `);
  const before = els.get("#public-selected").innerHTML;
  assert.ok(before.includes("等待获取歌单名称"));
  assert.ok(!before.includes("<b>7108</b>"), "数字 ID 不应再作标题");
  enqueue("/app/fnmusic-ext/api/public-playlists/7108", {
    ok: true, data: { name: "华语速爆新歌", cover_url: "", track_count: 30 },
  });
  await global.ensurePublicSelectionDetails();
  const after = els.get("#public-selected").innerHTML;
  assert.ok(after.includes("华语速爆新歌"));
  assert.ok(!after.includes("正在获取歌单名称"));
  const callsAfterFirst = fetchCalls.length;
  await global.ensurePublicSelectionDetails();
  assert.strictEqual(fetchCalls.length, callsAfterFirst, "已有名称/缓存命中时不再请求");
});

test("已选歌单：详情失败显示获取失败与重试按钮，重试成功恢复名称", async () => {
  reset();
  vm.runInThisContext(`
    publicSelection = [{ provider: "lx", source: "kg", kind: "chart", id: "8888" }];
    $("#public-playlists-browser").hidden = false;
  `);
  enqueue("/app/fnmusic-ext/api/public-playlists/8888", new Error("音源服务不可达"));
  await global.ensurePublicSelectionDetails();
  const failed = els.get("#public-selected").innerHTML;
  assert.ok(failed.includes("名称获取失败"));
  assert.ok(failed.includes("data-public-retry"), "失败项应有重试按钮");
  assert.ok(!failed.includes("<b>8888</b>"));
  const callsAfterFail = fetchCalls.length;
  await global.ensurePublicSelectionDetails();
  assert.strictEqual(fetchCalls.length, callsAfterFail, "失败缓存期间不重复请求");
  enqueue("/app/fnmusic-ext/api/public-playlists/8888", {
    ok: true, data: { name: "TOP500", cover_url: "", track_count: 500 },
  });
  await global.retryPublicDetail(0);
  const okHtml = els.get("#public-selected").innerHTML;
  assert.ok(okHtml.includes("TOP500"));
  assert.ok(!okHtml.includes("名称获取失败"));
});

function resetPublicBrowser(overrides = {}) {
  reset();
  vm.runInThisContext(`
    publicSelectionDetailSeq++;
    publicSelection = []; publicCapabilities = null; publicDetailCache.clear();
    publicState = {
      provider: "musicbox", source: "netease", channel: "top", keyword: "", category: "", sort: "",
      page: 1, seq: publicState.seq + 1, loading: false, bulk: null, items: [], hasMore: false,
      total: 0, cursor: "", cursors: {1: ""}, ...${JSON.stringify(overrides)},
    };
  `);
}

function deferPublicResponse(endpoint) {
  let resolve;
  let reject;
  const body = new Promise((yes, no) => { resolve = yes; reject = no; });
  enqueue(`/app/fnmusic-ext/api/public-playlists/${endpoint}`, {
    __rawResponse: true, resp: { ok: true, status: 200, json: () => body },
  });
  return { resolve, reject };
}

const publicPage = (ids, has_more = true, extra = {}) => ({
  ok: true, items: ids.map((id) => ({ id, name: id })), has_more, total: 99999, ...extra,
});

for (const bulk of [false, true]) {
  for (const condition of ["source", "channel", "provider"]) {
    test(`公共歌单：${bulk ? "连续" : "普通"}请求在切换 ${condition} 时立即失效`, async () => {
      resetPublicBrowser({ provider: "lxmusic", source: "kw", hasMore: true });
      const old = deferPublicResponse("");
      const pending = bulk ? global.loadPublicRest() : global.loadPublicList();
      await tick(0);
      const waiting = deferPublicResponse(condition === "provider" ? "capabilities" : "categories");
      const select = els.get(`#public-${condition}`);
      select.value = { source: "kg", channel: "charts", provider: "musicbox" }[condition];
      const change = select.dispatch("change");
      const requestCount = fetchCalls.length;
      old.resolve(publicPage(["旧酷我歌单"]));
      await pending;
      assert.strictEqual(fetchCalls.length, requestCount, "旧连续加载不得请求混合条件的下一页");
      assert.deepStrictEqual(vm.runInThisContext("publicState.items"), []);
      assert.strictEqual(vm.runInThisContext("publicState.page"), 1);
      assert.ok(!els.get("#public-list").innerHTML.includes("旧酷我歌单"));
      if (condition === "provider") {
        enqueue("/app/fnmusic-ext/api/public-playlists/categories", { ok: true, categories: [] });
      }
      enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["新条件歌单"], false));
      waiting.resolve(condition === "provider"
        ? { ok: true, sources: [{ id: "netease", name: "网易", playback_available: true }] }
        : { ok: true, categories: [] });
      await change;
      const item = vm.runInThisContext("publicState.items[0]");
      assert.strictEqual(item.id, "新条件歌单");
      assert.strictEqual(item.source, condition === "provider" ? "netease" : condition === "source" ? "kg" : "kw");
      assert.strictEqual(item.provider, condition === "provider" ? "musicbox" : "lx");
      assert.strictEqual(item.kind, condition === "source" ? "playlist" : "chart");
    });
  }
}

test("公共歌单：过期 capabilities 不重写控件、不继续旧刷新链", async () => {
  resetPublicBrowser();
  const old = deferPublicResponse("capabilities");
  els.get("#public-provider").value = "lxmusic";
  const first = els.get("#public-provider").dispatch("change");
  enqueue("/app/fnmusic-ext/api/public-playlists/capabilities", {
    ok: true, sources: [{ id: "netease", name: "新网易", playback_available: true }],
  });
  enqueue("/app/fnmusic-ext/api/public-playlists/categories", { ok: true, categories: [{ id: "new", name: "新分类" }] });
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["新网易榜单"], false));
  els.get("#public-provider").value = "musicbox";
  await els.get("#public-provider").dispatch("change");
  const count = fetchCalls.length;
  old.resolve({ ok: true, sources: [{ id: "kg", name: "过期酷狗", playback_available: true }] });
  await first;
  assert.strictEqual(fetchCalls.length, count);
  assert.strictEqual(vm.runInThisContext("publicState.source"), "netease");
  assert.ok(els.get("#public-source").innerHTML.includes("新网易"));
  assert.ok(!els.get("#public-source").innerHTML.includes("过期酷狗"));
  assert.ok(els.get("#public-category").innerHTML.includes("新分类"));
});

for (const failure of [false, true]) {
  test(`公共歌单：过期分类${failure ? "失败" : "成功"}不覆盖新分类/排序/列表`, async () => {
    resetPublicBrowser({ provider: "lxmusic", source: "kw" });
    const old = deferPublicResponse("categories");
    els.get("#public-source").value = "kg";
    const first = els.get("#public-source").dispatch("change");
    enqueue("/app/fnmusic-ext/api/public-playlists/categories", {
      ok: true, categories: [{ id: "new", name: "新分类" }], sorts: [{ id: "new-sort", name: "新排序" }],
    });
    enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["新结果"], false));
    els.get("#public-source").value = "wy";
    await els.get("#public-source").dispatch("change");
    if (failure) {
      enqueue("/app/fnmusic-ext/api/public-playlists/categories", new Error("旧分类失败"));
      old.resolve({ ok: false, error: "旧分类失败" });
    } else {
      old.resolve({ ok: true, categories: [{ id: "old", name: "旧分类" }], sorts: [{ id: "old-sort", name: "旧排序" }] });
    }
    await first;
    assert.ok(els.get("#public-category").innerHTML.includes("新分类"));
    assert.ok(!els.get("#public-category").innerHTML.includes("旧分类"));
    assert.strictEqual(vm.runInThisContext("publicState.sort"), "new-sort");
    assert.deepStrictEqual(vm.runInThisContext("publicState.items.map(it => it.id)"), ["新结果"]);
    assert.ok(!els.get("#public-note").textContent.includes("旧分类失败"));
    assert.strictEqual(fetchCalls.filter(c => c.path.endsWith("/public-playlists/")).length, 1);
  });
}

test("公共歌单：普通列表加载期间禁止连续加载与翻页", async () => {
  resetPublicBrowser({ page: 2, hasMore: true });
  const response = deferPublicResponse("");
  const pending = global.loadPublicList();
  assert.strictEqual(els.get("#public-load-rest").hidden, true);
  assert.strictEqual(els.get("#public-prev").disabled, true);
  assert.strictEqual(els.get("#public-next").disabled, true);
  await global.loadPublicRest();
  await els.get("#public-next").dispatch("click");
  await els.get("#public-prev").dispatch("click");
  assert.strictEqual(fetchCalls.length, 1, "隐藏/禁用之外，函数和事件也必须拒绝重叠请求");
  response.resolve(publicPage(["当前页"]));
  await pending;
  assert.strictEqual(els.get("#public-prev").disabled, false);
  assert.strictEqual(els.get("#public-next").disabled, false);
  assert.strictEqual(els.get("#public-load-rest").hidden, false);
});

test("公共歌单：新普通请求取消连续加载，迟到的批次不覆盖新列表", async () => {
  resetPublicBrowser({ hasMore: true });
  const old = deferPublicResponse("");
  const pending = global.loadPublicRest();
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["刷新结果"], false));
  await global.loadPublicList();
  old.resolve(publicPage(["旧批次"]));
  await pending;
  assert.deepStrictEqual(vm.runInThisContext("publicState.items.map(it => it.id)"), ["刷新结果"]);
  assert.strictEqual(vm.runInThisContext("publicState.bulk"), null);
  assert.strictEqual(vm.runInThisContext("publicState.loading"), false);
});

for (const ending of ["done", "stalled", "stopped", "failed", "capped"]) {
  test(`连续加载：${ending} 后可翻页并恢复普通单页视图`, async () => {
    resetPublicBrowser({ page: 2, hasMore: true });
    let pending;
    if (ending === "stopped") {
      const response = deferPublicResponse("");
      pending = global.loadPublicRest();
      await global.loadPublicRest(); // 第二次点击停止
      response.resolve(publicPage(["第三页"]));
    } else if (ending === "failed") {
      enqueue("/app/fnmusic-ext/api/public-playlists/", new Error("失败"), new Error("失败"));
    } else if (ending === "capped") {
      for (let page = 3; page < 503; page++) enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage([String(page)]));
    } else if (ending === "stalled") {
      enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["重复"]), publicPage(["重复"]));
    } else {
      enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["末页"], false));
    }
    await (pending || global.loadPublicRest());
    assert.strictEqual(vm.runInThisContext("publicState.bulk.active"), false);
    assert.strictEqual(els.get("#public-prev").disabled, false);
    assert.strictEqual(els.get("#public-next").disabled, ending === "done" || ending === "stalled");
    const targetPage = vm.runInThisContext("publicState.page - 1");
    enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["普通目标页"]));
    await els.get("#public-prev").dispatch("click");
    assert.strictEqual(vm.runInThisContext("publicState.page"), targetPage);
    assert.strictEqual(vm.runInThisContext("publicState.bulk"), null);
    assert.strictEqual(els.get("#public-page").textContent, String(targetPage));
    assert.deepStrictEqual(vm.runInThisContext("publicState.items.map(it => it.id)"), ["普通目标页"]);
  });
}

test("连续加载：失败重试同一页并保留累计范围，随后可下一页", async () => {
  resetPublicBrowser({ hasMore: true });
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["第二页"]), new Error("失败"), new Error("失败"));
  await global.loadPublicRest();
  assert.strictEqual(vm.runInThisContext("publicState.page"), 2);
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["第三页"]), publicPage(["第三页"]));
  await global.loadPublicRest();
  const pages = fetchCalls.filter(c => c.path.endsWith("/public-playlists/")).map(c => new URL(c.url, "http://test").searchParams.get("page"));
  assert.deepStrictEqual(pages, ["2", "3", "3", "3", "4"]);
  assert.ok(els.get("#public-page").textContent.includes("1–4"));
  assert.deepStrictEqual(vm.runInThisContext("publicState.items.map(it => it.id)"), ["第二页", "第三页"]);
});

test("连续加载：空页与过期 total/has_more 只请求一次就判停", async () => {
  resetPublicBrowser({ keyword: "空页", hasMore: true });
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage([]));
  await global.loadPublicRest();
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(vm.runInThisContext("publicState.hasMore"), false);
  assert.strictEqual(els.get("#public-load-rest").hidden, true);
});

test("搜索分页：过滤空窗口仍前进，真空页才停止", async () => {
  resetPublicBrowser({ keyword: "搜索" });
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage([], true, { raw_count: 20 }));
  await global.loadPublicList();
  assert.strictEqual(vm.runInThisContext("publicState.hasMore"), true);
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage([], true, { raw_count: 20 }), publicPage(["有效结果"]), publicPage([], true, { raw_count: 0 }));
  await global.loadPublicRest();
  assert.strictEqual(fetchCalls.length, 4);
  assert.deepStrictEqual(vm.runInThisContext("publicState.items.map(it => it.id)"), ["有效结果"]);
  assert.strictEqual(vm.runInThisContext("publicState.page"), 4);
  assert.strictEqual(vm.runInThisContext("publicState.hasMore"), false);
});

test("精品分页：按游标连续加载，完成后上一页保留目标游标", async () => {
  resetPublicBrowser({ channel: "highquality" });
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["第一页"], true, { next_cursor: "100" }));
  await global.loadPublicList();
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["第二页"], true, { next_cursor: "90" }), publicPage(["第三页"], false, { next_cursor: "80" }));
  await global.loadPublicRest();
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["第二页"], true, { next_cursor: "90" }));
  await els.get("#public-prev").dispatch("click");
  const cursors = fetchCalls.map(c => new URL(c.url, "http://test").searchParams.get("cursor"));
  assert.deepStrictEqual(cursors, ["", "100", "90", "100"]);
  assert.strictEqual(vm.runInThisContext("publicState.page"), 2);
  assert.strictEqual(vm.runInThisContext("publicState.bulk"), null);
});

test("精品分页：缺失或不推进的游标不从头重复加载", async () => {
  for (const cursor of ["", "100"]) {
    resetPublicBrowser({ channel: "highquality", hasMore: true, cursors: { 1: "", 2: "100" } });
    enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["第二页"], true, { next_cursor: cursor }));
    await global.loadPublicRest();
    assert.strictEqual(fetchCalls.length, 1);
    assert.strictEqual(vm.runInThisContext("publicState.hasMore"), false);
  }
});

test("已选名称：配置先于预览启动时，音源就绪后自动恢复且不启动其它音源", async () => {
  resetPublicBrowser({ channel: "charts" });
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_NETEASE_ENABLED: "true", FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
    FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: JSON.stringify([
      { provider: "musicbox", source: "netease", kind: "chart", id: "startup" },
      { provider: "lx", source: "kg", kind: "chart", id: "other-provider" },
    ]),
  } });
  enqueue("/app/fnmusic-ext/api/public-playlists/startup", new Error("未启动"), { ok: true, data: { name: "热歌榜" } });
  enqueue("/app/fnmusic-ext/api/public-playlists/other-provider", new Error("未启动"));
  await global.loadConfig(); await tick(0);
  assert.ok(els.get("#public-selected").innerHTML.includes("名称获取失败"));
  enqueue("/app/fnmusic-ext/api/public-playlists/capabilities", new Error("未启动"), {
    ok: true, sources: [{ id: "netease", name: "网易", playback_available: true }],
  });
  enqueue("/app/fnmusic-ext/api/preview", { ok: true, preview: true });
  enqueue("/app/fnmusic-ext/api/public-playlists/categories", { ok: true, categories: [] });
  enqueue("/app/fnmusic-ext/api/public-playlists/", publicPage(["热歌榜"], false));
  await global.showPublicBrowser(); await tick(0);
  assert.ok(els.get("#public-selected").innerHTML.includes("<b>热歌榜</b>"));
  assert.strictEqual(fetchCalls.filter(c => c.path.endsWith("/startup")).length, 2);
  assert.strictEqual(fetchCalls.filter(c => c.path.endsWith("/other-provider")).length, 1);
  const previews = fetchCalls.filter(c => c.path.endsWith("/api/preview")).map(c => JSON.parse(c.body).provider);
  assert.deepStrictEqual(previews, ["musicbox"]);
});

test("已选名称：能力刷新保留在途请求，完成失败后显式重试恢复", async () => {
  resetPublicBrowser();
  vm.runInThisContext('publicSelection = [{provider:"musicbox",source:"netease",kind:"playlist",id:"late-detail"}];');
  const old = deferPublicResponse("late-detail");
  const first = global.ensurePublicSelectionDetails();
  enqueue("/app/fnmusic-ext/api/public-playlists/capabilities", { ok: true, sources: [] });
  await global.loadPublicCapabilities();
  const joined = global.ensurePublicSelectionDetails();
  assert.strictEqual(fetchCalls.filter(c => c.path.endsWith("/late-detail")).length, 1);
  old.resolve({ ok: false, error: "旧失败" });
  await Promise.all([first, joined]);
  enqueue("/app/fnmusic-ext/api/preview", { ok: true, preview: true });
  enqueue("/app/fnmusic-ext/api/public-playlists/late-detail", { ok: true, data: { name: "恢复名称" } });
  await global.retryPublicDetail(0);
  assert.ok(els.get("#public-selected").innerHTML.includes("恢复名称"));
  assert.ok(!els.get("#public-selected").innerHTML.includes("名称获取失败"));
});

test("已选名称：已知名称/封面/数量跨身份回填复用缓存，默认榜单也缓存", async () => {
  resetPublicBrowser();
  global.setPublicSelection({ provider: "lx", source: "kg", kind: "playlist", id: "known", name: "已知名称", cover_url: "https://img.test/known", track_count: 1200 }, true);
  vm.runInThisContext('publicSelection = publicSelection.map(({provider,source,kind,id}) => ({provider,source,kind,id}));');
  await global.ensurePublicSelectionDetails();
  assert.strictEqual(fetchCalls.length, 0);
  const html = els.get("#public-selected").innerHTML;
  assert.ok(html.includes("已知名称") && html.includes("https://img.test/known") && html.includes("超过 1,000 首"));
  vm.runInThisContext('configValues = {FNMUSIC_NETEASE_ENABLED:"true"};');
  await global.initPublicDefaults();
  vm.runInThisContext('publicSelection = publicSelection.map(({provider,source,kind,id}) => ({provider,source,kind,id}));');
  await global.ensurePublicSelectionDetails();
  assert.strictEqual(fetchCalls.length, 0);
  assert.ok(els.get("#public-selected").innerHTML.includes("热歌榜"));
});

test("已选名称：瞬时失败缓存到期可恢复，不永久保留失败", async () => {
  resetPublicBrowser();
  vm.runInThisContext('publicSelection=[{provider:"lx",source:"kg",kind:"chart",id:"expiry"}];');
  enqueue("/app/fnmusic-ext/api/public-playlists/expiry", new Error("瞬时失败"));
  await global.ensurePublicSelectionDetails();
  vm.runInThisContext('publicDetailCache.get(publicEntryKey(publicSelection[0])).failedAt = Date.now() - 30001;');
  enqueue("/app/fnmusic-ext/api/public-playlists/expiry", { ok: true, data: { name: "到期恢复" } });
  await global.ensurePublicSelectionDetails();
  assert.strictEqual(fetchCalls.length, 2);
  assert.ok(els.get("#public-selected").innerHTML.includes("到期恢复"));
});

test("播放直连：新后端回填、收集并可兼容旧 schema", async () => {
  const schema = {
    FNMUSIC_NETEASE_DIRECT_PLAY: {},
    FNMUSIC_MUSICDL_DIRECT_PLAY: {},
    FNMUSIC_LX_DIRECT_PLAY: {},
    FNMUSIC_DOWNLOAD_LAYOUT: {},
  };
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_NETEASE_DIRECT_PLAY: "true",
    FNMUSIC_MUSICDL_DIRECT_PLAY: "false",
    FNMUSIC_LX_DIRECT_PLAY: "true",
    FNMUSIC_DOWNLOAD_LAYOUT: "artist_album",
  }, schema });
  await global.loadConfig();
  assert.strictEqual(els.get("#direct-netease").disabled, false);
  assert.strictEqual(els.get("#direct-netease").checked, true);
  assert.strictEqual(els.get("#direct-musicdl").checked, false);
  assert.strictEqual(els.get("#direct-lx").checked, true);
  let collected = vm.runInThisContext("collectConfig()");
  assert.strictEqual(els.get("#download-layout").disabled, false);
  assert.strictEqual(collected.FNMUSIC_DOWNLOAD_LAYOUT, "artist_album");
  assert.deepStrictEqual(
    ["FNMUSIC_NETEASE_DIRECT_PLAY", "FNMUSIC_MUSICDL_DIRECT_PLAY", "FNMUSIC_LX_DIRECT_PLAY"].map(key => collected[key]),
    [true, false, true]
  );

  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#direct-netease").disabled, true);
  assert.strictEqual(els.get("#direct-musicdl").disabled, true);
  assert.strictEqual(els.get("#direct-lx").disabled, true);
  assert.ok(!("FNMUSIC_NETEASE_DIRECT_PLAY" in vm.runInThisContext("collectConfig()")));
  assert.strictEqual(els.get("#download-layout").disabled, true);
  assert.ok(!("FNMUSIC_DOWNLOAD_LAYOUT" in vm.runInThisContext("collectConfig()")));
});

test("播放直连：八种组合与手工布尔别名独立回填", async () => {
  const keys = ["FNMUSIC_NETEASE_DIRECT_PLAY", "FNMUSIC_MUSICDL_DIRECT_PLAY", "FNMUSIC_LX_DIRECT_PLAY"];
  const schema = Object.fromEntries(keys.map((key) => [key, {}]));
  for (let combination = 0; combination < 8; combination += 1) {
    const expected = keys.map((key, index) => Boolean(combination & (1 << index)));
    const aliases = ["YES", "1", "on"];
    const values = Object.fromEntries(keys.map((key, index) => [key, expected[index] ? aliases[index] : "false"]));
    enqueue("/app/fnmusic-ext/api/config", { values, schema });
    await global.loadConfig();
    const result = vm.runInThisContext("collectConfig()");
    assert.deepStrictEqual(keys.map((key) => result[key]), expected);
  }
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#direct-netease").disabled, true);
  assert.ok(!("FNMUSIC_NETEASE_DIRECT_PLAY" in vm.runInThisContext("collectConfig()")));
});

test("允许 HTTP：新后端回填、收集并可兼容旧 schema", async () => {
  const schema = { FNMUSIC_NETEASE_DIRECT_PLAY: {}, FNMUSIC_DIRECT_ALLOW_HTTP: {} };
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_NETEASE_DIRECT_PLAY: "true",
    FNMUSIC_DIRECT_ALLOW_HTTP: "on",
  }, schema });
  await global.loadConfig();
  const box = els.get("#direct-allow-http");
  assert.strictEqual(box.disabled, false);
  // 布尔别名按「开启」回填，默认关闭
  assert.strictEqual(box.checked, true);
  box.checked = false;
  assert.strictEqual(vm.runInThisContext("collectConfig()").FNMUSIC_DIRECT_ALLOW_HTTP, false);
  box.checked = true;
  assert.strictEqual(vm.runInThisContext("collectConfig()").FNMUSIC_DIRECT_ALLOW_HTTP, true);

  // 旧后端不下发这个键：控件禁用，提交时不带上
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#direct-allow-http").disabled, true);
  assert.ok(!("FNMUSIC_DIRECT_ALLOW_HTTP" in vm.runInThisContext("collectConfig()")));
});

test("帮助弹窗：滚动恢复、焦点往返且不标脏", async () => {
  const template = stubEl();
  template.dataset.helpId = "direct-play";
  global.helpTemplates = [template];
  els.get("#help-modal").hidden = true;
  const trigger = stubEl();
  trigger.getAttribute = () => "播放直连帮助";
  document.body.style.overflow = "auto";
  const before = vm.runInThisContext("dirty");
  global.openHelp("direct-play", trigger);
  assert.strictEqual(els.get("#help-modal").hidden, false);
  assert.strictEqual(els.get("#help-title").textContent, "播放直连");
  assert.deepStrictEqual(els.get("#help-body")._children, [{ nodeName: "help-content" }]);
  assert.strictEqual(document.body.style.overflow, "hidden");
  global.closeHelp();
  assert.strictEqual(els.get("#help-modal").hidden, true);
  assert.strictEqual(document.body.style.overflow, "auto");
  assert.strictEqual(els.get("#help-body")._children.length, 0);
  assert.strictEqual(document.activeElement, trigger);
  assert.strictEqual(vm.runInThisContext("dirty"), before);
});

const ORGANIZE_PATH = "/app/fnmusic-ext/api/maintenance/organize";
function resetOrganize() {
  vm.runInThisContext("clearTimeout(organizeTimer); organizeTimer=null; organizeJob=null; organizeInfo=null; organizeConfirmation=null;");
  els.get("#organize-modal").hidden = true;
}

test("下载文件夹归类方式：新 schema 回填保存，旧 schema 不提交未知字段", async () => {
  enqueue("/app/fnmusic-ext/api/config", {
    values: { FNMUSIC_DOWNLOAD_LAYOUT: "artist_album" },
    schema: { FNMUSIC_DOWNLOAD_LAYOUT: {} },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#download-layout").value, "artist_album");
  assert.strictEqual(els.get("#download-layout").disabled, false);
  els.get("#download-layout").value = "album";
  assert.strictEqual(global.collectConfig().FNMUSIC_DOWNLOAD_LAYOUT, "album");
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#download-layout").disabled, true);
  assert.ok(!("FNMUSIC_DOWNLOAD_LAYOUT" in global.collectConfig()));
});

test("落盘方式：三种模式回填保存，非法值回落，旧后端不提交未知字段", async () => {
  for (const mode of ["auto", "direct", "staged"]) {
    enqueue("/app/fnmusic-ext/api/config", {
      values: { FNMUSIC_TEE_SAVE_MODE: mode },
      schema: { FNMUSIC_TEE_SAVE_MODE: {} },
    });
    await global.loadConfig();
    assert.strictEqual(els.get("#tee-save-mode").disabled, false);
    assert.strictEqual(els.get("#tee-save-mode").value, mode);
    assert.strictEqual(global.collectConfig().FNMUSIC_TEE_SAVE_MODE, mode);
  }
  els.get("#tee-save-mode").value = "invalid";
  assert.strictEqual(global.collectConfig().FNMUSIC_TEE_SAVE_MODE, "auto");
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#tee-save-mode").disabled, true);
  assert.ok(!("FNMUSIC_TEE_SAVE_MODE" in global.collectConfig()));
});

const organizeResponse = (status, extra = {}) => ({ ok: true, root: "/vol1/music", layout: "flat", job: {
  id: "organize-1", status, phase: "scan", layout: "flat", scanned: 3, moved: 2,
  unchanged: 1, skipped: 0, failed: 0, errors: [], details: [], ...extra,
} });

test("整理 Beta：目录或方式未保存时不弹窗、不提交", async () => {
  reset();
  resetOrganize();
  enqueue("/app/fnmusic-ext/api/config", { values: {
    FNMUSIC_TEE_SAVE_DIR: "/vol1/new", FNMUSIC_DOWNLOAD_LAYOUT: "artist",
  } });
  await global.loadConfig();
  enqueue(ORGANIZE_PATH, { ok: true, root: "/vol1/music", layout: "flat", job: null });
  els.get("#organize-modal").hidden = true;
  await global.openOrganizeModal();
  assert.strictEqual(els.get("#organize-modal").hidden, true);
  const posts = fetchCalls.filter((call) => call.path === ORGANIZE_PATH && call.method === "POST");
  assert.strictEqual(posts.length, 0);
});

test("整理 Beta：显示实际目录和风险，确认提交并提示重扫", async () => {
  reset();
  resetOrganize();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  enqueue(ORGANIZE_PATH, { ...organizeResponse("running"), job: null });
  els.get("#organize-modal").hidden = true;
  await global.openOrganizeModal();
  assert.strictEqual(els.get("#organize-modal").hidden, false);
  assert.ok(els.get("#organize-warning").textContent.includes("/vol1/music"));
  assert.ok(els.get("#organize-warning").textContent.includes("可能导致歌曲暂时无法播放"));
  assert.strictEqual(document.activeElement, els.get("#organize-cancel-btn"));
  enqueue(ORGANIZE_PATH, organizeResponse("running"));
  const first = global.startOrganize();
  await global.startOrganize();
  await first;
  const posts = fetchCalls.filter((call) => call.path === ORGANIZE_PATH && call.method === "POST");
  assert.strictEqual(posts.length, 1);
  assert.deepStrictEqual(JSON.parse(posts[0].body), {
    confirm_beta: true, root: "/vol1/music", layout: "flat",
  });
  assert.ok(els.get("#organize-status").textContent.includes("整理中"));
  enqueue(ORGANIZE_PATH + "/organize-1", organizeResponse("completed", { moved: 2 }));
  await tick(1100);
  assert.ok(els.get("#organize-status").textContent.includes("请在飞牛音乐中重新扫描曲库"));
});

test("整理 Beta：检测表单未保存编辑及取消，不提交任务", async () => {
  resetOrganize();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  for (const [field, edited] of [["#download-layout", "artist"], ["#dir-download", "/new"]]) {
    const input = els.get(field);
    const old = input.value;
    input.value = edited;
    enqueue(ORGANIZE_PATH, { ok: true, root: "/vol1/music", layout: "flat", job: null });
    await global.openOrganizeModal();
    assert.strictEqual(els.get("#organize-modal").hidden, true);
    input.value = old;
  }
  enqueue(ORGANIZE_PATH, { ok: true, root: "/vol1/music", layout: "flat", job: null });
  await global.openOrganizeModal();
  assert.strictEqual(els.get("#organize-modal").hidden, false);
  global.closeOrganizeModal();
  await global.startOrganize();
  assert.strictEqual(fetchCalls.filter(call => call.method === "POST").length, 0);
});

test("整理 Beta：刷新恢复及重复点击只查询已有任务", async () => {
  resetOrganize();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  enqueue(ORGANIZE_PATH, organizeResponse("running"));
  await global.loadOrganizeStatus();
  enqueue(ORGANIZE_PATH + "/organize-1", organizeResponse("completed"));
  await global.openOrganizeModal();
  await tick(5);
  assert.strictEqual(fetchCalls.filter(call => call.method === "POST").length, 0);
  assert.strictEqual(els.get("#organize-modal").hidden, true);
  assert.ok(els.get("#organize-status").textContent.includes("整理完成"));
  resetOrganize();
});

test("整理 Beta：存在未保存编辑时不刷新用户目录、不提交", async () => {
  reset();
  resetOrganize();
  global.clearDirty();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}}; userStorageReady=true; userStorageStatus={users:[{guid:'u1',root:'/old'}]};");
  global.markDirty("用户目录草稿");
  enqueue(ORGANIZE_PATH, { ok: true, layout: "flat", requires_user: true, job: null });
  els.get("#organize-modal").hidden = true;

  await global.openOrganizeModal();

  assert.strictEqual(els.get("#organize-modal").hidden, true);
  assert.strictEqual(fetchCalls.filter((call) => call.path.endsWith("/api/maintenance/user-storage")).length, 0);
  assert.strictEqual(fetchCalls.filter((call) => call.path === ORGANIZE_PATH && call.method === "POST").length, 0);
  assert.ok(els.get("#toast").textContent.includes("请先保存未保存的更改"));
  global.clearDirty();
});

test("整理 Beta：用户目录请求期间出现编辑时不覆盖草稿并终止", async () => {
  reset();
  resetOrganize();
  global.clearDirty();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}}; userStorageReady=true; userStorageStatus={users:[{guid:'old-user',root:'/old'}]}; userStorageError='';");
  const originalFetch = global.fetch;
  let calls = 0;
  global.fetch = async () => {
    calls += 1;
    global.markDirty("请求期间的新编辑");
    return { ok: true, status: 200, json: async () => ({ ok: true, users: [{ guid: "new-user", root: "/new" }] }) };
  };
  let applied;
  try {
    applied = await global.loadUserStorage({ abortIfDirty: true });
  } finally {
    global.fetch = originalFetch;
  }

  assert.strictEqual(applied, false);
  assert.strictEqual(calls, 1);
  assert.strictEqual(vm.runInThisContext("userStorageStatus.users[0].root"), "/old");
  assert.strictEqual(vm.runInThisContext("dirty"), true);
  global.clearDirty();
});

test("公共歌单用户：切换保留草稿、仅提交修改用户、新用户为空", async () => {
  enqueue("/app/fnmusic-ext/api/config", {
    schema: { FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {} },
    values: { FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: "{}" },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ok: true, users: [{ guid: "a", name: "甲" }, { guid: "b", name: "乙" }, { guid: "new" }],
    public_playlists_by_user: {},
  });
  await global.loadConfig();
  await global.selectPublicUser("a");
  vm.runInThisContext(`publicSelection = [
    {provider:"musicbox",source:"netease",kind:"chart",id:"3778678"}
  ]; stashPublicUser(true);`);
  await global.selectPublicUser("b");
  assert.deepStrictEqual(vm.runInThisContext("publicSelection"), []);
  vm.runInThisContext("stashPublicUser(true)");
  await global.selectPublicUser("new");
  assert.deepStrictEqual(vm.runInThisContext("publicSelection"), []);
  assert.strictEqual(global.anyPublicMusicboxSelection(), true);
  await global.selectPublicUser("a");
  assert.strictEqual(vm.runInThisContext("publicSelection[0].id"), "3778678");
  const changes = JSON.parse(global.collectConfig().FNMUSIC_PUBLIC_PLAYLISTS_BY_USER);
  assert.deepStrictEqual(Object.keys(changes).sort(), ["a", "b"]);
  assert.deepStrictEqual(changes.b, []);
  enqueue("/app/fnmusic-ext/api/config", {values:{}});
  await global.loadConfig();
});

test("公共歌单用户：查询失败禁用配置，重试恢复", async () => {
  enqueue("/app/fnmusic-ext/api/config", {
    schema: { FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {} }, values: {},
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", new Error("数据库不可读"));
  await global.loadConfig();
  assert.strictEqual(els.get("#public-user").disabled, true);
  assert.strictEqual(els.get("#public-playlists-browser").hidden, true);
  assert.ok(els.get("#public-users-note").textContent.includes("失败"));
  assert.strictEqual(global.collectConfig().FNMUSIC_PUBLIC_PLAYLISTS_BY_USER, undefined);
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {ok:true, users:[{guid:"a"}]});
  await global.loadMusicUsers();
  assert.strictEqual(els.get("#public-user").disabled, false);
  enqueue("/app/fnmusic-ext/api/config", {values:{}});
  await global.loadConfig();
});

test("公共歌单用户：切换用户后丢弃旧详情响应", async () => {
  vm.runInThisContext(`
    configSchema.FNMUSIC_PUBLIC_PLAYLISTS_BY_USER = {};
    $("#public-playlists-enabled").checked = true;
    publicUsersReady = true; publicUsers = [{guid:"a"},{guid:"b"}];
    publicUserGuid = "a"; publicSelectionMap = {a:[
      {provider:"musicbox",source:"netease",kind:"playlist",id:"7108"}
    ],b:[]}; publicSelection = publicSelectionMap.a;
    publicDetailCache.clear(); $("#public-playlists-browser").hidden = false;
  `);
  let finish;
  enqueue("/app/fnmusic-ext/api/public-playlists/7108", {
    __rawResponse: true, resp: {ok:true, status:200, json:()=>new Promise(resolve=>{finish=resolve;})},
  });
  const pending = global.ensurePublicSelectionDetails();
  await tick(0);
  assert.strictEqual(typeof finish, "function");
  await global.selectPublicUser("b");
  if (finish) finish({ok:true, item:{id:"7108",name:"旧用户详情"}});
  await pending;
  assert.deepStrictEqual(vm.runInThisContext("publicSelection"), []);
  assert.ok(!els.get("#public-selected").innerHTML.includes("旧用户详情"));
  enqueue("/app/fnmusic-ext/api/config", {values:{}});
  await global.loadConfig();
});

test("已选歌单拖动：插入下标按静止中线判定上/下半区", async () => {
  const origins = [
    { top: 100, height: 60 }, // A
    { top: 168, height: 60 }, // B
    { top: 236, height: 60 }, // C
  ];
  // 拖 A：落在 B 中线之下、C 中线之上 -> 插到 B 之后
  assert.strictEqual(global.publicReorderDropIndex(0, 220, origins), 1);
  // 拖 A：所有其它中线之下 -> 末尾
  assert.strictEqual(global.publicReorderDropIndex(0, 300, origins), 2);
  // 拖 A：所有中线之上 -> 原位
  assert.strictEqual(global.publicReorderDropIndex(0, 50, origins), 0);
  // 拖 C：落在 A、B 中线之间 -> 插到 A 之后
  assert.strictEqual(global.publicReorderDropIndex(2, 150, origins), 1);
  assert.strictEqual(global.publicReorderDropIndex(-1, 150, origins), -1);
  assert.strictEqual(global.publicReorderDropIndex(0, NaN, origins), 0);
});

test("已选歌单拖动：让位位移把其余条目推开并留出插入槽", async () => {
  const origins = [
    { top: 100, height: 60 },
    { top: 168, height: 60 },
    { top: 236, height: 60 },
  ];
  // A 插到 B、C 之间：B 上移一格，C 不动，A 的空槽落在 B 与 C 之间
  assert.deepStrictEqual(global.publicReorderOffsets(0, 1, origins, 8), [68, -68, 0]);
  // C 插到最前：A、B 各下移一格
  assert.deepStrictEqual(global.publicReorderOffsets(2, 0, origins, 8), [68, 68, -136]);
  // 不等高条目按各自高度堆叠，不允许互相压住
  const uneven = [
    { top: 0, height: 40 },
    { top: 48, height: 80 },
    { top: 136, height: 40 },
  ];
  assert.deepStrictEqual(global.publicReorderOffsets(1, 0, uneven, 8), [88, -48, 0]);
  const tops = global.publicReorderOffsets(1, 0, uneven, 8).map((dy, i) => uneven[i].top + dy);
  const spans = tops.map((top, i) => [top, top + uneven[i].height]).sort((a, b) => a[0] - b[0]);
  spans.slice(1).forEach((span, i) => assert.ok(span[0] >= spans[i][1], "让位后条目不能重叠"));
});

test("已选歌单拖动：只有列表内且视口内的松手才算有效放置", async () => {
  const rect = { left: 10, top: 20, right: 410, bottom: 620 };
  const view = { width: 420, height: 800 };
  assert.strictEqual(global.publicReorderPointerInside(200, 300, rect, view), true);
  assert.strictEqual(global.publicReorderPointerInside(10, 20, rect, view), true);
  assert.strictEqual(global.publicReorderPointerInside(410, 620, rect, view), true);
  assert.strictEqual(global.publicReorderPointerInside(9, 300, rect, view), false);
  assert.strictEqual(global.publicReorderPointerInside(200, 621, rect, view), false);
  assert.strictEqual(global.publicReorderPointerInside(500, 300, rect, view), false);
  assert.strictEqual(global.publicReorderPointerInside(200, 300, rect, { width: 0, height: 0 }), false);
  assert.strictEqual(global.publicReorderPointerInside(NaN, 300, rect, view), false);
  assert.strictEqual(global.publicReorderPointerInside(200, 300, { left: 0, top: 0, right: 0, bottom: 0 }, view), false);
  assert.strictEqual(global.publicReorderPointerInside(200, 300, null, view), false);
});

test("已选歌单拖动：松手后才提交顺序并打脏，原位与越界不提交", async () => {
  reset();
  vm.runInThisContext(`
    delete configSchema.FNMUSIC_PUBLIC_PLAYLISTS_BY_USER;
    publicSyncAll = false;
    publicSelection = [
      {provider:"musicbox",source:"netease",kind:"playlist",id:"a"},
      {provider:"musicbox",source:"netease",kind:"chart",id:"b"},
      {provider:"lx",source:"kg",kind:"playlist",id:"c"},
    ];
    dirty = false;
  `);
  assert.strictEqual(global.reorderPublicSelectionTo(2, 0), true);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["c", "a", "b"]);
  assert.strictEqual(vm.runInThisContext("dirty"), true);
  assert.strictEqual(els.get("#save-note").textContent, "公共歌单顺序已修改");
  assert.strictEqual(global.reorderPublicSelectionTo(1, 1), false);
  assert.strictEqual(global.reorderPublicSelectionTo(0, 9), false);
  assert.strictEqual(global.reorderPublicSelectionTo(-1, 0), false);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["c", "a", "b"]);
  global.movePublicSelection(0, 1);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["a", "c", "b"]);
  els.get("#public-playlists-enabled").checked = false;
  assert.strictEqual(global.reorderPublicSelectionTo(0, 2), false);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["a", "c", "b"]);
  els.get("#public-playlists-enabled").checked = true;
});

test("已选歌单拖动：长按才浮起卡片，拖动让位，松手提交，拖出列表取消", async () => {
  reset();
  vm.runInThisContext(`
    delete configSchema.FNMUSIC_PUBLIC_PLAYLISTS_BY_USER;
    publicSelection = [
      {provider:"musicbox",source:"netease",kind:"playlist",id:"a",_name:"A"},
      {provider:"musicbox",source:"netease",kind:"chart",id:"b",_name:"B"},
      {provider:"lx",source:"kg",kind:"playlist",id:"c",_name:"C"},
    ];
    dirty = false;
  `);
  global.renderPublicSelected();
  const box = els.get("#public-selected");
  const originalQsa = box.querySelectorAll;
  const originalRect = box.getBoundingClientRect;
  const rows = [0, 1, 2].map((index) => {
    const row = stubEl();
    row.dataset.publicIndex = String(index);
    row.closest = (sel) => (sel === "#public-selected .public-selected" ? row : null);
    row.getBoundingClientRect = () => ({
      top: 100 + index * 68, height: 60, left: 10, width: 380,
      right: 390, bottom: 160 + index * 68,
    });
    return row;
  });
  box.querySelectorAll = (sel) => (sel === ".public-selected" ? rows : []);
  box.getBoundingClientRect = () => ({ top: 100, left: 10, right: 390, bottom: 296 });
  const prevWidth = global.window.innerWidth;
  const prevHeight = global.window.innerHeight;
  global.window.innerWidth = 800;
  global.window.innerHeight = 600;
  try {
    // 未到 320ms 不浮起
    global.publicReorderPointerDown({ target: rows[0], button: 0, pointerId: 7, clientX: 100, clientY: 120 });
    assert.strictEqual(vm.runInThisContext("publicReorderSession.phase"), "pending");
    await tick(340);
    assert.strictEqual(vm.runInThisContext("publicReorderSession.phase"), "dragging");
    assert.ok(document.body._children.some((el) => el.id === "public-reorder-ghost"), "长按后必须浮起卡片");
    assert.ok(document.body.classList.contains("is-public-reordering"));
    // 指针拖出列表：松手不得改动顺序
    global.publicReorderPointerMove({ pointerId: 7, clientX: 500, clientY: 120, preventDefault() {} });
    global.publicReorderPointerUp({ pointerId: 7, clientX: 500, clientY: 120 });
    assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["a", "b", "c"]);
    assert.strictEqual(vm.runInThisContext("dirty"), false, "拖出列表取消后不能打脏");
    assert.strictEqual(document.body.classList.contains("is-public-reordering"), false);
    assert.strictEqual(vm.runInThisContext("publicReorderSession"), null);
    // 列表内拖到 B 中线之下、C 中线之上：B 上移让位，源槽下移
    global.publicReorderPointerDown({ target: rows[0], button: 0, pointerId: 8, clientX: 100, clientY: 120 });
    await tick(340);
    global.publicReorderPointerMove({ pointerId: 8, clientX: 100, clientY: 220, preventDefault() {} });
    assert.strictEqual(vm.runInThisContext("publicReorderSession.dropIndex"), 1);
    assert.strictEqual(rows[1].style.transform, "translateY(-68px)");
    assert.strictEqual(rows[0].style.transform, "translateY(68px)");
    assert.ok(rows[0].classList.contains("is-reorder-source"));
    global.publicReorderPointerUp({ pointerId: 8, clientX: 100, clientY: 220 });
    assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["b", "a", "c"]);
    assert.strictEqual(vm.runInThisContext("dirty"), true);
    assert.strictEqual(els.get("#save-note").textContent, "公共歌单顺序已修改");
  } finally {
    box.querySelectorAll = originalQsa;
    box.getBoundingClientRect = originalRect;
    if (prevWidth === undefined) delete global.window.innerWidth; else global.window.innerWidth = prevWidth;
    if (prevHeight === undefined) delete global.window.innerHeight; else global.window.innerHeight = prevHeight;
    if (document.body._children) document.body._children = [];
    vm.runInThisContext("publicReorderSession = null;");
  }
});

test("已选歌单拖动：详情重绘保留会话，条目被移除时取消且不改顺序", async () => {
  reset();
  vm.runInThisContext(`
    delete configSchema.FNMUSIC_PUBLIC_PLAYLISTS_BY_USER;
    publicSelection = [
      {provider:"musicbox",source:"netease",kind:"playlist",id:"a"},
      {provider:"musicbox",source:"netease",kind:"chart",id:"b"},
    ];
    publicReorderSession = {
      pointerId: 1, from: 0, entryKey: publicEntryKey(publicSelection[0]),
      phase: "dragging", dropIndex: 0,
      origins: [{top:0,height:40,left:0,width:300},{top:48,height:40,left:0,width:300}],
      gap: 8, ghost: null, holdTimer: null, captureEl: null,
    };
  `);
  global.renderPublicSelected();
  assert.ok(vm.runInThisContext("publicReorderSession !== null"), "同一条目重绘后会话必须保留");
  vm.runInThisContext("publicSelection.splice(0, 1);");
  global.renderPublicSelected();
  assert.strictEqual(vm.runInThisContext("publicReorderSession"), null, "条目被移除后必须取消拖动");
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["b"]);
});

test("网易账号歌单：只勾选已保存用户，允许全选当前用户和保存空名单", async () => {
  reset();
  const key = "FNMUSIC_NETEASE_PLAYLIST_USER_GUIDS";
  const roster = { ok: true, users: [{ guid: "a", name: "甲" }, { guid: "b", name: "乙" }, { guid: "new", name: "新增" }] };
  enqueue("/app/fnmusic-ext/api/config", {
    schema: { [key]: {} },
    values: {
      FNMUSIC_MUSICDL_ENABLED: "true",
      FNMUSIC_NETEASE_MY_PLAYLISTS: "true",
      FNMUSIC_NETEASE_PLAYLIST_RESIDENT: "true",
      [key]: '["a","b"]',
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", roster);
  await global.loadConfig();
  assert.strictEqual(els.get("#netease-playlists-card").hidden, false);
  const list = els.get("#netease-users-list");
  assert.deepStrictEqual(list._children.map((row) => row._children[0].checked), [true, true, false]);
  assert.strictEqual(global.collectConfig()[key], undefined);
  const first = list._children[0]._children[0];
  first.checked = false;
  await first.dispatch("change");
  assert.strictEqual(global.collectConfig()[key], '["b"]');
  await els.get("#netease-users-select-all").dispatch("click");
  assert.strictEqual(global.collectConfig()[key], '["a","b","new"]');
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ...roster, users: [...roster.users, { guid: "later", name: "之后新增" }],
  });
  await els.get("#netease-users-retry").dispatch("click");
  assert.strictEqual(list._children.at(-1)._children[0].checked, false);
  assert.strictEqual(global.collectConfig()[key], '["a","b","new"]');
  await els.get("#netease-users-clear").dispatch("click");
  assert.strictEqual(global.collectConfig()[key], "[]");
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    __rawResponse: true,
    resp: { ok: false, status: 501, json: async () => ({ detail: "直连模式不支持读取飞牛音乐用户" }) },
  });
  await els.get("#netease-users-retry").dispatch("click");
  assert.strictEqual(global.collectConfig()[key], undefined);
  assert.ok(els.get("#netease-users-note").textContent.includes("飞牛桌面"));
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", roster);
  await els.get("#netease-users-retry").dispatch("click");
  assert.strictEqual(global.collectConfig()[key], "[]");
});

test("公共歌单：全部用户与个人配置独立记忆并同时提交", async () => {
  reset();
  const shared = [{ provider: "musicbox", source: "netease", kind: "chart", id: "all-1" }];
  const userA = [{ provider: "musicbox", source: "netease", kind: "chart", id: "a-1" }];
  const userB = [{ provider: "lx", source: "kg", kind: "playlist", id: "b-1" }];
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: {},
    },
    presence: { FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: true },
    values: {
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: "false",
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: JSON.stringify(shared),
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: JSON.stringify({ a: userA, b: userB }),
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ok: true,
    users: [{ guid: "a", name: "甲" }, { guid: "b", name: "乙" }],
    public_playlists_by_user: { a: userA, b: userB },
  });
  await global.loadConfig();
  await global.selectPublicUser("a");
  vm.runInThisContext(`publicSelection.push(
    {provider:"musicbox",source:"netease",kind:"chart",id:"a-2"}
  ); stashPublicUser(true);`);
  global.movePublicSelection(1, -1);
  vm.runInThisContext(`
    publicSelection.splice(1, 1);
    stashPublicUser(true);
  `);
  await global.selectPublicUser("b");
  vm.runInThisContext(`publicSelection.push(
    {provider:"lx",source:"kg",kind:"playlist",id:"b-2"}
  ); stashPublicUser(true);`);
  await global.selectPublicUser("a");

  els.get("#public-playlists-sync-all").checked = true;
  await els.get("#public-playlists-sync-all").dispatch("change");
  assert.strictEqual(vm.runInThisContext("publicSyncAll"), true);
  assert.strictEqual(els.get("#public-user").disabled, true);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["all-1"]);
  vm.runInThisContext(`publicSelection.push(
    {provider:"musicbox",source:"netease",kind:"chart",id:"all-2"}
  ); stashPublicUser(true);`);
  global.movePublicSelection(1, -1);
  vm.runInThisContext(`
    publicSelection.splice(1, 1);
    stashPublicUser(true);
  `);

  els.get("#public-playlists-sync-all").checked = false;
  await els.get("#public-playlists-sync-all").dispatch("change");
  assert.strictEqual(vm.runInThisContext("publicSyncAll"), false);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["a-2"]);
  let values = global.collectConfig();
  assert.strictEqual(values.FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL, false);
  assert.deepStrictEqual(
    JSON.parse(values.FNMUSIC_PUBLIC_PLAYLISTS_SELECTION).map(({id}) => id),
    ["all-2"],
  );
  const changes = JSON.parse(values.FNMUSIC_PUBLIC_PLAYLISTS_BY_USER);
  assert.deepStrictEqual(changes.a.map(({id}) => id), ["a-2"]);
  assert.deepStrictEqual(changes.b.map(({id}) => id), ["b-1", "b-2"]);

  // 保存后的完整回填恢复两套草稿；随后共享列表显式清空也必须持久化为 []。
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: {},
    },
    presence: { FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: true },
    values: {
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: "false",
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: JSON.stringify([{ ...shared[0], id: "all-2" }]),
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: JSON.stringify({
        a: [{ ...userA[0], id: "a-2" }],
        b: [{ ...userB[0], id: "b-1" }, { ...userB[0], id: "b-2" }],
      }),
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ok: true,
    users: [{ guid: "a", name: "甲" }, { guid: "b", name: "乙" }],
    public_playlists_by_user: {
      a: [{ ...userA[0], id: "a-2" }],
      b: [{ ...userB[0], id: "b-1" }, { ...userB[0], id: "b-2" }],
    },
  });
  await global.loadConfig();
  await global.selectPublicUser("a");
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["a-2"]);
  els.get("#public-playlists-sync-all").checked = true;
  await els.get("#public-playlists-sync-all").dispatch("change");
  assert.deepStrictEqual(vm.runInThisContext("publicSelection.map(({id})=>id)"), ["all-2"]);
  vm.runInThisContext(`
    publicSelection.splice(0, 1);
    stashPublicUser(true);
  `);
  values = global.collectConfig();
  assert.deepStrictEqual(JSON.parse(values.FNMUSIC_PUBLIC_PLAYLISTS_SELECTION), []);

  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: {},
    },
    presence: { FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: true },
    values: {
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: "[]",
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: JSON.stringify({ a: [], b: [] }),
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ok: true,
    users: [{ guid: "a", name: "甲" }, { guid: "b", name: "乙" }],
    public_playlists_by_user: { a: [], b: [] },
  });
  await global.loadConfig();
  assert.strictEqual(vm.runInThisContext("publicSyncAll"), true);
  assert.deepStrictEqual(vm.runInThisContext("publicSelection"), []);
});

test("公共歌单：共享模式用户查询失败仍可编辑全部列表", async () => {
  reset();
  const shared = [{ provider: "musicbox", source: "netease", kind: "chart", id: "all" }];
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: {},
    },
    values: {
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: JSON.stringify(shared),
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: "{}",
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", new Error("数据库不可读"));
  await global.loadConfig();
  assert.strictEqual(vm.runInThisContext("publicSelectionEditable()"), true);
  assert.strictEqual(els.get("#public-user").disabled, true);
  assert.strictEqual(els.get("#public-playlists-browser").hidden, false);
  assert.ok(els.get("#public-users-note").textContent.includes("共享"));
  assert.strictEqual(global.setPublicSelection({
    provider: "lx", source: "kg", kind: "playlist", id: "new", name: "新歌单",
  }, true), true);
});

test("公共歌单：旧后端缺少全用户开关时禁用且不提交未知字段", async () => {
  reset();
  vm.runInThisContext(`
    configSchema = { FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {} };
    configValues = {
      FNMUSIC_NETEASE_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: "{}",
    };
    configPresence = {};
    applyConfigToForm();
  `);
  assert.strictEqual(els.get("#public-playlists-sync-all").disabled, true);
  assert.strictEqual(
    global.collectConfig().FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL,
    undefined,
  );
});

test("洛雪超时设置：loadConfig 回填默认与已存参数 + 输入标脏", async () => {
  reset();
  // 缺省回填默认值
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#lx-resolver-timeout").value, "8.0");
  assert.strictEqual(els.get("#lx-url-timeout").value, "15.0");
  assert.strictEqual(els.get("#lx-probe-timeout").value, "3.0");

  // 回填持久化自定义值
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {
    LX_RESOLVER_TIMEOUT: "12.5",
    LX_URL_TIMEOUT: "25.0",
    LX_PROBE_TIMEOUT: "4.5",
  } });
  await global.loadConfig();
  assert.strictEqual(els.get("#lx-resolver-timeout").value, "12.5");
  assert.strictEqual(els.get("#lx-url-timeout").value, "25.0");
  assert.strictEqual(els.get("#lx-probe-timeout").value, "4.5");

  // 输入标脏
  els.get("#save-bar").classList.remove("show");
  els.get("#lx-resolver-timeout").dispatch("input");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);

  els.get("#save-bar").classList.remove("show");
  els.get("#lx-url-timeout").dispatch("input");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);

  els.get("#save-bar").classList.remove("show");
  els.get("#lx-probe-timeout").dispatch("input");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
});

test("洛雪超时设置：collectConfig 校验小数/整数范围（1–300），非法输入提示并拒绝", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: {
      LX_SOURCE_LIST: JSON.stringify([{ name: "甲", url: "file:///a.js", active: true }]),
    },
  });
  await global.loadConfig();
  const qsa = global.document.querySelectorAll;
  global.document.querySelectorAll = (sel) =>
    sel === "input[name=provider]" ? [{ value: "lxmusic", checked: true }] : qsa(sel);
  els.get("#panel-lxmusic").hidden = false;

  try {
    // 正常取值与小数支持
    els.get("#lx-resolver-timeout").value = "12.5";
    els.get("#lx-url-timeout").value = "25.0";
    els.get("#lx-probe-timeout").value = "4.5";
    let cfg = global.collectConfig();
    assert.strictEqual(cfg.LX_RESOLVER_TIMEOUT, 12.5);
    assert.strictEqual(cfg.LX_URL_TIMEOUT, 25.0);
    assert.strictEqual(cfg.LX_PROBE_TIMEOUT, 4.5);

    // 边界值 1 与 300 通过
    els.get("#lx-resolver-timeout").value = "1";
    els.get("#lx-url-timeout").value = "300";
    els.get("#lx-probe-timeout").value = "1.0";
    cfg = global.collectConfig();
    assert.strictEqual(cfg.LX_RESOLVER_TIMEOUT, 1);
    assert.strictEqual(cfg.LX_URL_TIMEOUT, 300);
    assert.strictEqual(cfg.LX_PROBE_TIMEOUT, 1);

    // 非法值（<1, >300, 非数, 空白）抛错
    for (const bad of ["0.9", "0", "-5", "300.1", "500", "abc", "", "   "]) {
      els.get("#lx-resolver-timeout").value = bad;
      assert.throws(() => global.collectConfig(), /单次解析超时必须是 1–300 秒的数字/);
      els.get("#lx-resolver-timeout").value = "8.0";

      els.get("#lx-url-timeout").value = bad;
      assert.throws(() => global.collectConfig(), /取链总超时必须是 1–300 秒的数字/);
      els.get("#lx-url-timeout").value = "15.0";

      els.get("#lx-probe-timeout").value = bad;
      assert.throws(() => global.collectConfig(), /直链探活超时必须是 1–300 秒的数字/);
      els.get("#lx-probe-timeout").value = "3.0";
    }
  } finally {
    global.document.querySelectorAll = qsa;
  }
});

test("洛雪超时设置：面板隐藏时即使包含无效值也不阻断保存且不提交超时参数", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  els.get("#panel-lxmusic").hidden = true;
  els.get("#lx-resolver-timeout").value = "invalid";
  els.get("#lx-url-timeout").value = "0";
  els.get("#lx-probe-timeout").value = "999";

  const cfg = global.collectConfig();
  assert.strictEqual("LX_RESOLVER_TIMEOUT" in cfg, false);
  assert.strictEqual("LX_URL_TIMEOUT" in cfg, false);
  assert.strictEqual("LX_PROBE_TIMEOUT" in cfg, false);
});

test("Web 搜索结果数量：loadConfig 回填默认与已存值 + 输入标脏", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: { FNMUSIC_WEB_SEARCH_RESULT_LIMIT: {} } });
  await global.loadConfig();
  assert.strictEqual(els.get("#search-web-limit").value, "50");
  assert.strictEqual(els.get("#search-web-limit").disabled, false);

  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: { FNMUSIC_WEB_SEARCH_RESULT_LIMIT: "120" },
    schema: { FNMUSIC_WEB_SEARCH_RESULT_LIMIT: {} },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#search-web-limit").value, "120");

  els.get("#save-bar").classList.remove("show");
  els.get("#search-web-limit").dispatch("input");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
});

test("Web 搜索结果数量：collectConfig 校验 1–200 整数，空白按默认提交", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: { FNMUSIC_WEB_SEARCH_RESULT_LIMIT: {} } });
  await global.loadConfig();

  for (const [text, expected] of [["80", 80], ["1", 1], ["200", 200], ["", 50], ["   ", 50]]) {
    els.get("#search-web-limit").value = text;
    assert.strictEqual(global.collectConfig().FNMUSIC_WEB_SEARCH_RESULT_LIMIT, expected, text);
  }
  for (const bad of ["0", "201", "-3", "12.5", "abc"]) {
    els.get("#search-web-limit").value = bad;
    assert.throws(() => global.collectConfig(), /Web 搜索结果数量必须是 1–200 的整数/, bad);
  }
  els.get("#search-web-limit").value = "80";
});

test("Web 搜索结果数量：旧后端缺 schema 时禁用且不提交未知键", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_WEB_SEARCH_RESULT_LIMIT: "80" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#search-web-limit").disabled, true);
  assert.strictEqual(els.get("#search-web-limit").value, "80");
  els.get("#search-web-limit").value = "999"; // 即使无效也不提交，不阻断保存
  const cfg = global.collectConfig();
  assert.ok(!("FNMUSIC_WEB_SEARCH_RESULT_LIMIT" in cfg));
});

test("HTML：搜索设置含 Web 搜索结果数量输入与问号说明", () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const field = /<input class="input" id="search-web-limit" type="number" min="1" max="200" step="1"/;
  assert.ok(field.test(html), "搜索设置卡片应有 #search-web-limit 数字输入（1-200）");
  const help = html.match(/<template data-help-id="search">[\s\S]*?<\/template>/);
  assert.ok(help, "搜索设置帮助模板存在");
  assert.ok(help[0].includes("不会自动请求下一页"), "帮助需说明官方网页单曲不翻页");
  assert.ok(help[0].includes("适度设置"), "帮助需引导适度设置数值");
  assert.ok(help[0].includes("不影响 App"), "帮助需说明不影响 App");
});

test("导航折叠：一级纯折叠不跳页、不标脏，localStorage 记忆状态", async () => {
  reset();
  const storageTitle = els.get("#nav-storage-title");
  const storageSubs = els.get("#nav-storage-subs");
  const advancedTitle = els.get("#nav-advanced-title");
  const advancedSubs = els.get("#nav-advanced-subs");
  const experimentalTitle = els.get("#nav-experimental-title");
  const experimentalSubs = els.get("#nav-experimental-subs");

  // 首访收起
  global.setNavGroupExpanded("storage", false, false);
  global.setNavGroupExpanded("advanced", false, false);
  global.setNavGroupExpanded("experimental", false, false);
  assert.strictEqual(storageTitle.getAttribute("aria-expanded"), "false");
  assert.strictEqual(storageSubs.hidden, true);
  assert.strictEqual(advancedTitle.getAttribute("aria-expanded"), "false");
  assert.strictEqual(advancedSubs.hidden, true);
  assert.strictEqual(experimentalTitle.getAttribute("aria-expanded"), "false");
  assert.strictEqual(experimentalSubs.hidden, true);

  // 点击展开储存
  await storageTitle.dispatch("click");
  assert.strictEqual(storageTitle.getAttribute("aria-expanded"), "true");
  assert.strictEqual(storageSubs.hidden, false);
  assert.strictEqual(global.window.localStorage.getItem("fnmusic-nav-storage-expanded"), "true");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);

  // 再次点击收起
  await storageTitle.dispatch("click");
  assert.strictEqual(storageTitle.getAttribute("aria-expanded"), "false");
  assert.strictEqual(storageSubs.hidden, true);
  assert.strictEqual(global.window.localStorage.getItem("fnmusic-nav-storage-expanded"), "false");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);

  // 点击展开高级
  await advancedTitle.dispatch("click");
  assert.strictEqual(advancedTitle.getAttribute("aria-expanded"), "true");
  assert.strictEqual(advancedSubs.hidden, false);
  assert.strictEqual(global.window.localStorage.getItem("fnmusic-nav-advanced-expanded"), "true");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);

  // 点击展开实验功能
  await experimentalTitle.dispatch("click");
  assert.strictEqual(experimentalTitle.getAttribute("aria-expanded"), "true");
  assert.strictEqual(experimentalSubs.hidden, false);
  assert.strictEqual(global.window.localStorage.getItem("fnmusic-nav-experimental-expanded"), "true");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), false);
});

test("导航切页：切子页自动展开一级分组并联动高亮", () => {
  reset();
  const storageTitle = els.get("#nav-storage-title");
  const storageSubs = els.get("#nav-storage-subs");
  const advancedTitle = els.get("#nav-advanced-title");
  const advancedSubs = els.get("#nav-advanced-subs");
  const experimentalTitle = els.get("#nav-experimental-title");
  const experimentalSubs = els.get("#nav-experimental-subs");
  const bottomStorage = els.get("#bottom-storage-trigger");
  const bottomAdvanced = els.get("#bottom-advanced-trigger");
  const bottomExperimental = els.get("#bottom-experimental-trigger");

  // 切到 tee（边听边存）
  global.switchPage("tee");
  assert.strictEqual(storageTitle.getAttribute("aria-expanded"), "true");
  assert.strictEqual(storageSubs.hidden, false);
  assert.strictEqual(storageTitle.classList.contains("active"), true);
  assert.strictEqual(bottomStorage.classList.contains("active"), true);
  assert.strictEqual(advancedTitle.classList.contains("active"), false);
  assert.strictEqual(bottomAdvanced.classList.contains("active"), false);

  // 切到 llm（大模型）
  global.switchPage("llm");
  assert.strictEqual(advancedTitle.getAttribute("aria-expanded"), "true");
  assert.strictEqual(advancedSubs.hidden, false);
  assert.strictEqual(advancedTitle.classList.contains("active"), true);
  assert.strictEqual(bottomAdvanced.classList.contains("active"), true);
  assert.strictEqual(storageTitle.classList.contains("active"), false);
  assert.strictEqual(bottomStorage.classList.contains("active"), false);
  assert.strictEqual(experimentalTitle.classList.contains("active"), false);
  assert.strictEqual(bottomExperimental.classList.contains("active"), false);

  // 切到 exp-layout（目录归类与整理）
  global.switchPage("exp-layout");
  assert.strictEqual(experimentalTitle.getAttribute("aria-expanded"), "true");
  assert.strictEqual(experimentalSubs.hidden, false);
  assert.strictEqual(experimentalTitle.classList.contains("active"), true);
  assert.strictEqual(bottomExperimental.classList.contains("active"), true);
  assert.strictEqual(storageTitle.classList.contains("active"), false);
  assert.strictEqual(advancedTitle.classList.contains("active"), false);

  // 切到 settings（常规页）
  global.switchPage("settings");
  assert.strictEqual(storageTitle.classList.contains("active"), false);
  assert.strictEqual(advancedTitle.classList.contains("active"), false);
  assert.strictEqual(experimentalTitle.classList.contains("active"), false);
  assert.strictEqual(bottomStorage.classList.contains("active"), false);
  assert.strictEqual(bottomAdvanced.classList.contains("active"), false);
  assert.strictEqual(bottomExperimental.classList.contains("active"), false);
});

test("导航归属：「搜索设置」保留在高级分组并联动展开高亮", () => {
  reset();
  const advancedTitle = els.get("#nav-advanced-title");
  const advancedSubs = els.get("#nav-advanced-subs");
  const storageSubs = els.get("#nav-storage-subs");
  global.switchPage("search");
  assert.strictEqual(advancedTitle.getAttribute("aria-expanded"), "true", "搜索页应展开高级分组");
  assert.strictEqual(advancedSubs.hidden, false);
  assert.strictEqual(advancedTitle.classList.contains("active"), true);
  assert.notStrictEqual(storageSubs.hidden, undefined, "储存分组仍可独立折叠");
  global.switchPage("overview");
  assert.strictEqual(advancedTitle.classList.contains("active"), false, "切走后父级高亮清除");
});

test("移动底导航：父项弹子菜单支持外点/Escape/focus返回", async () => {
  reset();
  els.get("#cleanup-modal").hidden = true;
  els.get("#organize-modal").hidden = true;
  const trigger = els.get("#bottom-storage-trigger");
  const menu = els.get("#bottom-storage-menu");
  const otherEl = stubEl();

  // 初始收起（对应 HTML 上的 hidden 属性与 aria-expanded="false"）
  menu.hidden = true;
  trigger.setAttribute("aria-expanded", "false");

  assert.strictEqual(menu.hidden, true);

  // 点击触发项弹出菜单并获得焦点
  await trigger.dispatch("click");
  assert.strictEqual(menu.hidden, false);
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "true");

  // 按 Escape 关闭并 focus 返回 trigger
  await global.window.dispatch("keydown", { key: "Escape", preventDefault: () => {} });
  assert.strictEqual(menu.hidden, true);
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "false");
  assert.strictEqual(global.document.activeElement, trigger);

  // 再次打开
  await trigger.dispatch("click");
  assert.strictEqual(menu.hidden, false);

  // 外点关闭并 focus 返回 trigger
  await global.window.dispatch("click", { target: otherEl });
  assert.strictEqual(menu.hidden, true);
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "false");
  assert.strictEqual(global.document.activeElement, trigger);
});

test("移动底导航：实验功能子菜单独立打开并回焦", async () => {
  reset();
  els.get("#cleanup-modal").hidden = true;
  els.get("#organize-modal").hidden = true;
  const trigger = els.get("#bottom-experimental-trigger");
  const menu = els.get("#bottom-experimental-menu");

  menu.hidden = true;
  trigger.setAttribute("aria-expanded", "false");
  await trigger.dispatch("click");
  assert.strictEqual(menu.hidden, false);
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "true");

  await global.window.dispatch("keydown", { key: "Escape", preventDefault: () => {} });
  assert.strictEqual(menu.hidden, true);
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "false");
  assert.strictEqual(global.document.activeElement, trigger);
});

test("公共歌单用户：直连 403/501 明确显示安全架构限制与飞牛桌面引导，失败不当空列表覆写", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    schema: { FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {} },
    values: { FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: JSON.stringify({ u1: [{ provider: "musicbox", id: "100" }] }) },
  });

  // 直连 403
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    __rawResponse: true,
    resp: { ok: false, status: 403, json: async () => ({ ok: false, error: "需要管理员" }) },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#public-user").disabled, true);
  const note403 = els.get("#public-users-note").textContent;
  assert.ok(note403.includes("安全架构限制"), `应包含安全架构限制: ${note403}`);
  assert.ok(note403.includes("飞牛桌面"), `应引导飞牛桌面: ${note403}`);
  assert.strictEqual(global.collectConfig().FNMUSIC_PUBLIC_PLAYLISTS_BY_USER, undefined);

  // 直连 501
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    __rawResponse: true,
    resp: { ok: false, status: 501, json: async () => ({ detail: "直连模式不支持读取飞牛音乐用户，请在飞牛桌面内打开管理台" }) },
  });
  await global.loadMusicUsers();
  assert.strictEqual(els.get("#public-user").disabled, true);
  const note501 = els.get("#public-users-note").textContent;
  assert.ok(note501.includes("安全架构限制"), `应包含安全架构限制: ${note501}`);
  assert.ok(note501.includes("飞牛桌面"), `应引导飞牛桌面: ${note501}`);
  assert.strictEqual(global.collectConfig().FNMUSIC_PUBLIC_PLAYLISTS_BY_USER, undefined);
});

test("高级洛雪页：关闭自动切换时保留平台优选值并禁用排序", async () => {
  reset();
  const schema = {
    FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
    FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" },
    FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
    FNMUSIC_LX_ENABLED: { kind: "bool" },
    FNMUSIC_NETEASE_ENABLED: { kind: "bool" },
    FNMUSIC_MUSICDL_ENABLED: { kind: "bool" },
    FNMUSIC_PLAY_QUALITY: { kind: "enum" },
    FNMUSIC_DOWNLOAD_QUALITY: { kind: "enum" },
  };
  enqueue("/app/fnmusic-ext/api/config", { schema, values: {
    FNMUSIC_LX_AUTO_SWITCH: "false",
    FNMUSIC_LX_PLATFORM_PREFERRED: "true",
    LX_SOURCE_LIST: JSON.stringify([
      { id: "source-b", name: "源乙", url: "https://s/b.js", active: true },
      { id: "source-a", name: "源甲", url: "https://s/a.js", active: true },
      { id: "inactive", name: "未激活源", url: "https://s/c.js", active: false },
    ]),
    FNMUSIC_LX_SOURCE_ORDER: '["source-a","source-b"]',
    FNMUSIC_LX_ENABLED: "false", FNMUSIC_NETEASE_ENABLED: "true", FNMUSIC_MUSICDL_ENABLED: "false",
  } });
  await global.loadConfig();
  assert.strictEqual(els.get("#lx-auto-switch").checked, false);
  assert.strictEqual(els.get("#lx-platform-preferred").checked, true);
  assert.strictEqual(els.get("#lx-platform-preferred-row").hidden, true);
  assert.strictEqual(global.canReorderLxSources(), false);
  assert.ok(els.get("#lx-source-order-list").innerHTML.indexOf("源甲") < els.get("#lx-source-order-list").innerHTML.indexOf("源乙"));
  assert.ok(!els.get("#lx-source-order-list").innerHTML.includes("未激活源"));
  const values = global.collectConfig();
  assert.ok(!("FNMUSIC_LX_PLATFORM_PREFERRED" in values), "关闭后隐藏值不提交，避免清空保存值");
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a", "source-b"]);
  global.moveLxSource("source-b", -1);
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a", "source-b"], "关闭时排序函数不得更改顺序");
});

test("高级洛雪页：开启自动切换后显示并提交保留的平台优选值", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { schema: {
    FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
    FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" },
    FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
  }, values: {
    FNMUSIC_LX_AUTO_SWITCH: "false", FNMUSIC_LX_PLATFORM_PREFERRED: "true",
    FNMUSIC_LX_SOURCE_ORDER: "[]", LX_SOURCE_LIST: "[]",
  } });
  await global.loadConfig();
  els.get("#lx-auto-switch").checked = true;
  els.get("#lx-auto-switch").dispatch("change");
  assert.strictEqual(els.get("#lx-platform-preferred-row").hidden, false);
  assert.strictEqual(els.get("#lx-platform-preferred").checked, true);
  assert.strictEqual(global.collectConfig().FNMUSIC_LX_PLATFORM_PREFERRED, true);
});

test("洛雪排序：激活源按稳定 ID 单独排序，停用保留、删除清理且不搬动管理列表", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", { schema: {
    FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
    FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" },
    FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
  }, values: {
    FNMUSIC_LX_AUTO_SWITCH: "true", FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-a","source-b"]',
    LX_SOURCE_LIST: JSON.stringify([
      { id: "source-b", name: "源乙", url: "https://s/b.js", active: true },
      { id: "source-a", name: "源甲", url: "https://s/a.js", active: true },
      { id: "source-c", name: "未激活源", url: "https://s/c.js", active: false },
    ]),
  } });
  await global.loadConfig();
  assert.strictEqual(global.canReorderLxSources(), true);
  const sourceManagementBefore = els.get("#lx-source-list").innerHTML;
  assert.ok(els.get("#lx-source-order-list").innerHTML.indexOf("源甲") < els.get("#lx-source-order-list").innerHTML.indexOf("源乙"));
  assert.strictEqual(global.moveLxSource("source-b", -1), true);
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-b", "source-a"]);
  assert.strictEqual(els.get("#lx-source-list").innerHTML, sourceManagementBefore, "排序不能搬动原源管理列表");
  global.deactivateLxSource(1);
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-b", "source-a"], "停用后保留历史位置");
  global.deleteLxSource(0);
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a"], "删除后清理稳定 ID");
});

test("高级页保存：排序并入一次配置提交，避免重复提交源管理列表", async () => {
  reset();
  const sourceList = [
    { id: "source-a", name: "源甲", url: "https://s/a.js", active: true },
    { id: "source-b", name: "源乙", url: "https://s/b.js", active: true },
  ];
  const schema = {
    FNMUSIC_MUSICDL_ENABLED: { kind: "bool" }, FNMUSIC_NETEASE_ENABLED: { kind: "bool" },
    FNMUSIC_LX_ENABLED: { kind: "bool" }, FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
    FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" }, FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
  };
  qsaRegistry.set("input[name=provider]", [{ value: "lxmusic", checked: true }]);
  enqueue("/app/fnmusic-ext/api/config", { schema, values: {
    FNMUSIC_LX_ENABLED: "true", FNMUSIC_NETEASE_ENABLED: "false", FNMUSIC_MUSICDL_ENABLED: "false",
    FNMUSIC_LX_AUTO_SWITCH: "true", FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-a","source-b"]', LX_SOURCE_LIST: JSON.stringify(sourceList),
    LX_RESOLVER_TIMEOUT: "8.0", LX_URL_TIMEOUT: "15.0", LX_PROBE_TIMEOUT: "3.0",
  } });
  enqueue("/app/fnmusic-ext/api/config", { ok: true, changed: [], actions: [] });
  enqueue("/app/fnmusic-ext/api/config", { schema, values: {
    FNMUSIC_LX_ENABLED: "true", FNMUSIC_NETEASE_ENABLED: "false", FNMUSIC_MUSICDL_ENABLED: "false",
    FNMUSIC_LX_AUTO_SWITCH: "true", FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-b","source-a"]', LX_SOURCE_LIST: JSON.stringify(sourceList),
    LX_RESOLVER_TIMEOUT: "8.0", LX_URL_TIMEOUT: "15.0", LX_PROBE_TIMEOUT: "3.0",
  } });
  await global.loadConfig();
  global.switchPage("lx");
  assert.strictEqual(global.moveLxSource("source-b", -1), true);
  await global.saveConfig();
  const configPut = fetchCalls.find((call) => call.path.endsWith("/api/config") && call.method === "PUT");
  const configValues = JSON.parse(configPut.body).values;
  assert.ok(!("LX_SOURCE_LIST" in configValues), "高级排序保存不得重做源列表激活");
  assert.strictEqual(configValues.FNMUSIC_LX_SOURCE_ORDER, '["source-b","source-a"]', "排序并入同一次保存");
  const reorderCall = fetchCalls.find((call) => call.path.endsWith("/api/lx/source/reorder"));
  assert.strictEqual(reorderCall, undefined, "保存后不能追加排序请求");
});

test("高级页保存：排序返回 409 忙时 toast 提示洛雪源正忙并恢复保存前顺序", async () => {
  reset();
  const sourceList = [
    { id: "source-a", name: "源甲", url: "https://s/a.js", active: true },
    { id: "source-b", name: "源乙", url: "https://s/b.js", active: true },
  ];
  const schema = {
    FNMUSIC_LX_ENABLED: { kind: "bool" }, FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
    FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" }, FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
  };
  qsaRegistry.set("input[name=provider]", [{ value: "lxmusic", checked: true }]);
  enqueue("/app/fnmusic-ext/api/config", { schema, values: {
    FNMUSIC_LX_ENABLED: "true", FNMUSIC_LX_AUTO_SWITCH: "true",
    FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-a","source-b"]', LX_SOURCE_LIST: JSON.stringify(sourceList),
  } });
  enqueue("/app/fnmusic-ext/api/config", { ok: true, complete: false, changed: [], actions: [
    { kind: "lx_reorder", op: "reorder", ok: false, error: "源操作正忙", category: "source_operation_busy" },
  ] });
  enqueue("/app/fnmusic-ext/api/config", { schema, values: {
    FNMUSIC_LX_ENABLED: "true", FNMUSIC_LX_AUTO_SWITCH: "true",
    FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-a","source-b"]', LX_SOURCE_LIST: JSON.stringify(sourceList),
  } });
  enqueue("/app/fnmusic-ext/api/status", { ok: true, current_provider: "lxmusic", processes: {} });

  await global.loadConfig();
  global.switchPage("lx");
  assert.strictEqual(global.moveLxSource("source-b", -1), true);
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-b", "source-a"]);
  await global.saveConfig();
  assert.ok(els.get("#toast").textContent.includes("忙"));
  assert.strictEqual(els.get("#toast").className, "toast fail");
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a", "source-b"], "失败后恢复保存前顺序");
});

test("洛雪排序：关闭自动切换时禁止 touchstart 触屏默认动作", async () => {
  reset();
  const itemEl = stubEl();
  itemEl.dataset.sourceId = "source-a";
  const container = els.get("#lx-source-order-list");
  container.querySelectorAll = (sel) => (sel === ".lx-order-item" ? [itemEl] : []);
  enqueue("/app/fnmusic-ext/api/config", { schema: {
    FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
    FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" },
    FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
  }, values: {
    FNMUSIC_LX_AUTO_SWITCH: "false", FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-a"]',
    LX_SOURCE_LIST: JSON.stringify([{ id: "source-a", name: "源甲", url: "https://s/a.js", active: true }]),
  } });
  await global.loadConfig();
  let prevented = false;
  await itemEl.dispatch("touchstart", { preventDefault: () => { prevented = true; } });
  assert.strictEqual(prevented, true, "自动切换关闭时 touchstart 必须被阻止默认行为");
});

/* ------------------------------ 洛雪平台显示顺序（#181） ------------------------------ */
// 源甲声明 kw/wy/mg，源乙声明全部五个平台；运行状态只在洛雪主音源下带 platforms。
function lxPlatformOrderFixture({ autoSwitch = "true", lxSources = "kw,kg,tx,wy,mg", statusCount = 1, withSchema = true,
  platforms = null } = {}) {
  const schema = {
    FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" }, FNMUSIC_LX_PLATFORM_PREFERRED: { kind: "bool" },
    FNMUSIC_LX_SOURCE_ORDER: { kind: "str" },
    ...(withSchema ? { LX_SOURCES: { kind: "csv" } } : {}),
  };
  enqueue("/app/fnmusic-ext/api/config", { schema, values: {
    FNMUSIC_LX_AUTO_SWITCH: autoSwitch, FNMUSIC_LX_PLATFORM_PREFERRED: "false",
    FNMUSIC_LX_SOURCE_ORDER: '["source-a","source-b"]',
    LX_SOURCE_LIST: JSON.stringify([
      { id: "source-a", name: "源甲", url: "https://s/a.js", active: true },
      { id: "source-b", name: "源乙", url: "https://s/b.js", active: true },
    ]),
    LX_SOURCES: lxSources,
  } });
  const status = { version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: { state: "ready", sources: platforms || [
      { id: "source-a", status: "success", url: "https://s/a.js", platforms: ["kw", "wy", "mg"] },
      { id: "source-b", status: "success", url: "https://s/b.js", platforms: ["kw", "kg", "tx", "wy", "mg"] },
    ] } };
  for (let index = 0; index < statusCount; index += 1) enqueue("/app/fnmusic-ext/api/status", status);
}

// 取第 listIndex 个源已渲染的平台代码（按显示先后）。
function renderedLxPlatforms(html, listIndex) {
  const begin = html.indexOf(`id="lx-platforms-${listIndex}"`);
  assert.ok(begin >= 0, `未渲染第 ${listIndex} 个源的平台列表`);
  const next = Array.from(html.matchAll(/id="lx-platforms-(\d+)"/g), (match) => match.index).find((at) => at > begin);
  const block = html.slice(begin, next === undefined ? html.length : next);
  return Array.from(block.matchAll(/class="lx-platform-item"[^>]*data-platform="([^"]+)"/g), (match) => match[1]);
}

test("洛雪平台顺序：点源名展开该源平台并按 LX_SOURCES 先后显示，未收录的平台排在后面（#181）", async () => {
  reset();
  lxPlatformOrderFixture({ lxSources: " kg，tx, wy,tx ", statusCount: 3 });
  await global.loadConfig();
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["kg", "tx", "wy"], "中英文逗号、空白与重复项归一");
  let html = els.get("#lx-source-order-list").innerHTML;
  assert.ok(!html.includes("lx-platform-item"), "默认收起，不渲染平台");
  assert.ok(html.includes('class="lx-order-toggle"') && html.includes('aria-expanded="false"'));
  await global.loadStatus();
  assert.deepStrictEqual(global.lxSourcePlatforms("source-a"), ["wy", "kw", "mg"]);
  global.toggleLxSourcePlatforms("source-a");
  html = els.get("#lx-source-order-list").innerHTML;
  assert.deepStrictEqual(renderedLxPlatforms(html, 0), ["wy", "kw", "mg"]);
  assert.ok(html.includes("酷我") && html.includes('<span class="lx-platform-code">kw</span>'));
  assert.ok(html.includes('aria-expanded="true"') && html.includes('aria-controls="lx-platforms-0"'));
  assert.ok(!html.includes('id="lx-platforms-1"'), "其它源保持收起");
  await global.loadStatus();
  html = els.get("#lx-source-order-list").innerHTML;
  assert.deepStrictEqual(renderedLxPlatforms(html, 0), ["wy", "kw", "mg"], "轮询重绘保留展开状态");
  global.toggleLxSourcePlatforms("source-a");
  assert.ok(!els.get("#lx-source-order-list").innerHTML.includes("lx-platform-item"), "再点一次收起");
  assert.ok(!("LX_SOURCES" in global.collectConfig()), "只展开不调整时不提交");
});

test("洛雪平台顺序：调整只调换该源可见平台的相对位置，标脏并随保存提交 LX_SOURCES（#181）", async () => {
  reset();
  qsaRegistry.set("input[name=provider]", [{ value: "lxmusic", checked: true }]);
  lxPlatformOrderFixture({ statusCount: 3 });
  await global.loadConfig();
  await global.loadStatus();
  assert.ok(!("LX_SOURCES" in global.collectConfig()), "未调整时不提交，避免覆盖别处改动的值");
  assert.strictEqual(global.moveLxPlatform("source-a", "wy", -1), true);
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["wy", "kg", "tx", "kw", "mg"], "kw 与 wy 对调，其余平台位置不动");
  assert.strictEqual(vm.runInThisContext("lxPlatformOrderDirty"), true);
  assert.strictEqual(els.get("#save-note").textContent, "洛雪平台顺序已修改，保存后生效");
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a", "source-b"], "平台调整不改动源顺序");
  // 声明全部平台的源上等价于普通拖动排序：kw 拖到末尾
  assert.strictEqual(global.reorderLxPlatformTo("source-b", "kw", 4), true);
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["wy", "kg", "tx", "mg", "kw"]);
  assert.strictEqual(global.reorderLxPlatformTo("source-b", "kw", 4), false, "位置不变不算修改");
  assert.strictEqual(global.reorderLxPlatformTo("source-a", "tx", 0), false, "不属于该源的平台拒绝");
  assert.strictEqual(global.reorderLxPlatformTo("source-b", "kw", 5), false, "越界目标拒绝");
  assert.strictEqual(global.collectConfig().LX_SOURCES, "wy,kg,tx,mg,kw");
  enqueue("/app/fnmusic-ext/api/config", { ok: true, changed: ["LX_SOURCES"], actions: [],
    values: { LX_SOURCES: "wy,kg,tx,mg,kw" } });
  global.switchPage("lx");
  await global.saveConfig();
  const configPut = fetchCalls.find((call) => call.path.endsWith("/api/config") && call.method === "PUT");
  const configValues = JSON.parse(configPut.body).values;
  assert.strictEqual(configValues.LX_SOURCES, "wy,kg,tx,mg,kw", "平台顺序并入同一次保存");
  assert.ok(!("LX_SOURCE_LIST" in configValues), "平台顺序保存不得重做源列表激活");
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["wy", "kg", "tx", "mg", "kw"], "按返回值回填");
  assert.strictEqual(vm.runInThisContext("lxPlatformOrderDirty"), false);
  assert.ok(!("LX_SOURCES" in global.collectConfig()), "保存后未再调整则不再提交");
  assert.strictEqual(els.get("#toast").className, "toast ok");
});

test("洛雪平台顺序：源里还有没收录的平台时，调整只动该源平台的相对位置，不挤走别的平台（#181）", async () => {
  // LX_SOURCES 还是默认的四个平台；源甲运行时还声明了 tx，源乙只声明 mg。
  const platforms = [
    { id: "source-a", status: "success", url: "https://s/a.js", platforms: ["kg", "wy", "kw", "tx"] },
    { id: "source-b", status: "success", url: "https://s/b.js", platforms: ["mg"] },
  ];
  const load = async () => {
    reset();
    qsaRegistry.set("input[name=provider]", [{ value: "lxmusic", checked: true }]);
    lxPlatformOrderFixture({ lxSources: "kg,wy,mg,kw", platforms });
    await global.loadConfig();
    await global.loadStatus();
    assert.deepStrictEqual(global.lxSourcePlatforms("source-a"), ["kg", "wy", "kw", "tx"]);
  };
  await load();
  // 没收录的 tx 拖到源甲最前：排在源甲第一个已收录平台之前，其余四个平台的相对位置不变
  assert.strictEqual(global.reorderLxPlatformTo("source-a", "tx", 0), true);
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["tx", "kg", "wy", "mg", "kw"]);
  assert.strictEqual(global.collectConfig().LX_SOURCES, "tx,kg,wy,mg,kw", "新收录的平台随保存一起提交");
  await load();
  // 已收录的 kw 拖到源甲最前：回到源甲已收录平台的槽位；tx 后面没有已收录平台，排到末尾
  assert.strictEqual(global.reorderLxPlatformTo("source-a", "kw", 0), true);
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["kw", "kg", "mg", "wy", "tx"]);
  await load();
  // wy 拖到源甲末尾：只和源甲自己的 kw 对调，源乙的 mg 仍在原处，tx 排在它后面那个已收录平台（wy）之前
  assert.strictEqual(global.reorderLxPlatformTo("source-a", "wy", 3), true);
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["kg", "kw", "mg", "tx", "wy"]);
  assert.deepStrictEqual(global.lxSourcePlatforms("source-a"), ["kg", "kw", "tx", "wy"], "展开列表与拖动结果一致");
});

test("洛雪平台顺序：上一次拖动没收到 dragend 时不残留，下一次源行与平台拖动照常（#181）", async () => {
  reset();
  const container = els.get("#lx-source-order-list");
  const itemEl = stubEl(); const rowEl = stubEl();
  itemEl.dataset.sourceId = "source-a"; itemEl.dataset.platform = "kw";
  rowEl.dataset.sourceId = "source-b";
  container.querySelectorAll = (sel) => (sel === ".lx-platform-item" ? [itemEl] : sel === ".lx-order-item" ? [rowEl] : []);
  lxPlatformOrderFixture();
  await global.loadConfig();
  await global.loadStatus();
  // 轮询重绘换掉了正在拖的平台元素，dragend 没送达：残留的平台拖动标记不能挡住源行
  vm.runInThisContext('draggingLxPlatform = { sourceId: "source-a", code: "kw" };');
  await rowEl.dispatch("dragstart", { preventDefault: () => {}, dataTransfer: { setData: () => {} } });
  assert.strictEqual(vm.runInThisContext("draggingLxPlatform"), null, "源行开始拖动时清掉残留的平台拖动标记");
  let rowAllowed = false;
  await rowEl.dispatch("dragover", { preventDefault: () => { rowAllowed = true; } });
  assert.strictEqual(rowAllowed, true, "源行 dragover 重新放行");
  // 反过来：残留的源拖动标记不跟着平台拖动走
  vm.runInThisContext('draggingLxSourceId = "source-b";');
  await itemEl.dispatch("dragstart", { preventDefault: () => {}, dataTransfer: { setData: () => {} } });
  assert.strictEqual(vm.runInThisContext("draggingLxSourceId"), "", "平台开始拖动时清掉残留的源拖动标记");
});

test("洛雪平台顺序：平台拖放只调整平台、不动源顺序，源行 drop 忽略平台拖动（#181）", async () => {
  reset();
  const container = els.get("#lx-source-order-list");
  const kwEl = stubEl(); const wyEl = stubEl(); const otherEl = stubEl(); const rowEl = stubEl();
  [kwEl, wyEl].forEach((el) => { el.dataset.sourceId = "source-a"; });
  kwEl.dataset.platform = "kw"; wyEl.dataset.platform = "wy";
  otherEl.dataset.sourceId = "source-b"; otherEl.dataset.platform = "kg";
  rowEl.dataset.sourceId = "source-a";
  container.querySelectorAll = (sel) => (sel === ".lx-platform-item" ? [kwEl, wyEl, otherEl]
    : sel === ".lx-order-item" ? [rowEl] : []);
  lxPlatformOrderFixture();
  await global.loadConfig();
  await global.loadStatus();
  let prevented = false; const data = {};
  await wyEl.dispatch("dragstart", { preventDefault: () => { prevented = true; },
    dataTransfer: { setData: (key, value) => { data[key] = value; }, effectAllowed: "" } });
  assert.strictEqual(prevented, false);
  assert.deepStrictEqual(JSON.parse(vm.runInThisContext("JSON.stringify(draggingLxPlatform)")),
    { sourceId: "source-a", code: "wy" });
  assert.strictEqual(data["text/plain"], "wy");
  let rowPrevented = false;
  await rowEl.dispatch("drop", { preventDefault: () => { rowPrevented = true; }, dataTransfer: { getData: () => "source-b" } });
  assert.strictEqual(rowPrevented, false, "拖的是平台，源行不接受");
  // dragover 与 drop 同口径：同源平台可放置，源行与别的源的平台显示不可放置
  rowPrevented = false;
  await rowEl.dispatch("dragover", { preventDefault: () => { rowPrevented = true; } });
  assert.strictEqual(rowPrevented, false, "拖平台时源行 dragover 不放行");
  let otherPrevented = false;
  await otherEl.dispatch("dragover", { preventDefault: () => { otherPrevented = true; } });
  assert.strictEqual(otherPrevented, false, "别的源的平台 dragover 不放行");
  let kwPrevented = false;
  await kwEl.dispatch("dragover", { preventDefault: () => { kwPrevented = true; } });
  assert.strictEqual(kwPrevented, true, "同源平台 dragover 放行");
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a", "source-b"]);
  // 落到别的源的平台项上：不接受
  await otherEl.dispatch("drop", { preventDefault: () => {}, stopPropagation: () => {} });
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["kw", "kg", "tx", "wy", "mg"], "跨源拖放不生效");
  await wyEl.dispatch("dragstart", { preventDefault: () => {}, dataTransfer: { setData: () => {} } });
  // 落到同源的 kw 上：wy 插到 kw 的位置
  await kwEl.dispatch("drop", { preventDefault: () => {}, stopPropagation: () => {} });
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["wy", "kg", "tx", "kw", "mg"]);
  assert.strictEqual(vm.runInThisContext("draggingLxPlatform"), null);
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-a", "source-b"], "平台拖放不改动源顺序");
  // 源拖动照旧：源乙落在源甲上。桩元素会累积每轮重绘的监听（真实 DOM 每次重绘都是新元素），
  // 这里换一个只绑定了一轮监听的桩，避免同一次 drop 被重复处理把结果翻回去。
  const rowEl2 = stubEl();
  rowEl2.dataset.sourceId = "source-a";
  container.querySelectorAll = (sel) => (sel === ".lx-order-item" ? [rowEl2] : []);
  global.renderLxSourceOrder();
  vm.runInThisContext('draggingLxSourceId = "source-b";');
  let rowAllowed = false;
  await rowEl2.dispatch("dragover", { preventDefault: () => { rowAllowed = true; } });
  assert.strictEqual(rowAllowed, true, "拖源行时源行 dragover 照旧放行");
  await rowEl2.dispatch("drop", { preventDefault: () => {}, dataTransfer: { getData: () => "source-b" } });
  assert.deepStrictEqual(global.getLxSourceOrder(), ["source-b", "source-a"]);
});

test("洛雪平台顺序：关闭自动切换时源不可排但平台仍可调整，源行 touchstart 不拦展开按钮（#181）", async () => {
  reset();
  const container = els.get("#lx-source-order-list");
  const rowEl = stubEl();
  rowEl.dataset.sourceId = "source-a";
  container.querySelectorAll = (sel) => (sel === ".lx-order-item" ? [rowEl] : []);
  lxPlatformOrderFixture({ autoSwitch: "false", statusCount: 2 });
  await global.loadConfig();
  assert.strictEqual(global.canReorderLxSources(), false);
  assert.strictEqual(global.canReorderLxPlatforms(), true);
  let html = els.get("#lx-source-order-list").innerHTML;
  assert.ok(html.includes('class="lx-order-item" draggable="false"'));
  const toggle = html.match(/<button class="lx-order-toggle"[^>]*>/);
  assert.ok(toggle && !toggle[0].includes("disabled") && toggle[0].includes('aria-expanded="false"'), "展开按钮保持可用");
  assert.ok(els.get("#lx-source-order-note").textContent.includes("平台显示顺序仍可调整"));
  let prevented = false;
  await rowEl.dispatch("touchstart", { preventDefault: () => { prevented = true; },
    target: { closest: (sel) => (sel === "button" ? {} : null) } });
  assert.strictEqual(prevented, false, "按钮上的触屏点击不能被拦");
  prevented = false;
  await rowEl.dispatch("touchstart", { preventDefault: () => { prevented = true; } });
  assert.strictEqual(prevented, true, "源行其余区域保持原有禁用行为");
  await global.loadStatus();
  assert.strictEqual(global.moveLxPlatform("source-b", "kw", 4), true);
  assert.deepStrictEqual(global.getLxPlatformOrder(), ["kg", "tx", "wy", "mg", "kw"]);
  assert.strictEqual(global.collectConfig().LX_SOURCES, "kg,tx,wy,mg,kw");
});

test("洛雪平台顺序：重绘后把焦点还给原来的平台项或按钮，按钮变不可用时退回平台项（#181）", async () => {
  reset();
  lxPlatformOrderFixture({ statusCount: 2 });
  await global.loadConfig();
  await global.loadStatus();
  global.toggleLxSourcePlatforms("source-b");
  const container = els.get("#lx-source-order-list");
  const previousCss = global.CSS;
  global.CSS = { escape: (value) => value };
  // 最小焦点桩：closest 只认自己被点名的类，容器按选择器返回“重绘后的新元素”
  const fake = (classes, dataset) => {
    const el = stubEl();
    classes.forEach((name) => el.classList.add(name));
    el.dataset = dataset;
    el.closest = (selector) => (selector.split(",").some((name) => el.classList.contains(name.trim().slice(1))) ? el : null);
    return el;
  };
  const wire = (button, chip) => {
    button.closest = (selector) => (selector === ".lx-platform-item" ? chip : null);
    chip.querySelector = (selector) => (selector === ".lx-platform-up" ? button : null);
  };
  const dataset = { sourceId: "source-b", platform: "kg" };
  const selectors = [];
  let freshChip = null;
  let freshUp = null;
  container.contains = () => true;
  container.querySelector = (selector) => { selectors.push(selector); return freshChip; };
  try {
    const oldChip = fake(["lx-platform-item"], dataset);
    global.document.activeElement = oldChip;
    freshChip = fake(["lx-platform-item"], dataset);
    global.renderLxSourceOrder();
    assert.deepStrictEqual(selectors, ['.lx-platform-item[data-source-id="source-b"][data-platform="kg"]']);
    assert.strictEqual(global.document.activeElement, freshChip, "焦点回到同一平台项的新元素");

    const oldChip2 = fake(["lx-platform-item"], dataset);
    const oldUp = fake(["lx-platform-up"], dataset);
    wire(oldUp, oldChip2);
    global.document.activeElement = oldUp;
    freshChip = fake(["lx-platform-item"], dataset);
    freshUp = fake(["lx-platform-up"], dataset);
    wire(freshUp, freshChip);
    selectors.length = 0;
    global.renderLxSourceOrder();
    assert.strictEqual(global.document.activeElement, freshUp, "焦点在「上移」上且仍可用：回到该按钮");

    freshUp.disabled = true; // 已到顶，重绘后按钮不可用
    global.document.activeElement = oldUp;
    global.renderLxSourceOrder();
    assert.strictEqual(global.document.activeElement, freshChip, "退回所在的平台项");

    // 展开按钮在源行里面：焦点要回到展开按钮而不是源行
    const oldToggle = fake(["lx-order-toggle", "lx-order-name"], { sourceId: "source-b" });
    global.document.activeElement = oldToggle;
    const freshToggle = fake(["lx-order-toggle"], {});
    container.querySelector = (selector) => { selectors.push(selector); return freshToggle; };
    selectors.length = 0;
    global.renderLxSourceOrder();
    assert.deepStrictEqual(selectors, ['.lx-order-toggle[data-source-id="source-b"]']);
    assert.strictEqual(global.document.activeElement, freshToggle);
  } finally {
    global.document.activeElement = undefined;
    if (previousCss === undefined) delete global.CSS; else global.CSS = previousCss;
  }
});

test("洛雪平台顺序：拿不到运行状态时展开只给提示，不猜测平台（#181）", async () => {
  reset();
  lxPlatformOrderFixture({ statusCount: 0 }); // 默认状态桩不带 lx_source
  await global.loadConfig();
  await global.loadStatus();
  global.toggleLxSourcePlatforms("source-a");
  const html = els.get("#lx-source-order-list").innerHTML;
  assert.ok(html.includes("拿不到运行状态"), "提示切到洛雪主音源");
  assert.ok(!html.includes("lx-platform-item"));
  assert.strictEqual(global.reorderLxPlatformTo("source-a", "kw", 0), false);
});

test("洛雪平台顺序：洛雪是主音源但服务不可用时提示服务不可用，而不是让人去切主音源（#181）", async () => {
  reset();
  lxPlatformOrderFixture({ statusCount: 1 });
  await global.loadConfig();
  await global.loadStatus();
  vm.runInThisContext('lxRuntimeSnapshot = { state: "unavailable", sources: [] };');
  global.toggleLxSourcePlatforms("source-a");
  let html = els.get("#lx-source-order-list").innerHTML;
  assert.ok(html.includes("洛雪服务暂不可用") && !html.includes("切到洛雪主音源"), "区分服务不可用与未切到洛雪");
  assert.ok(!html.includes("lx-platform-item"));
  // 有运行快照但该源初始化失败、没有平台声明
  vm.runInThisContext('lxRuntimeSnapshot = { state: "failed", sources: [{ id: "source-a", status: "failed" }] };');
  global.toggleLxSourcePlatforms("source-a");
  global.toggleLxSourcePlatforms("source-a");
  html = els.get("#lx-source-order-list").innerHTML;
  assert.ok(html.includes("该源还没拿到平台声明"), "提示确认脚本初始化成功");
  assert.strictEqual(global.moveLxPlatform("source-a", "kw", -1), false, "没有平台声明时仍不可调整");
});

test("洛雪平台顺序：旧后端 schema 没有 LX_SOURCES 时不允许调整也不提交（#181）", async () => {
  reset();
  lxPlatformOrderFixture({ withSchema: false });
  await global.loadConfig();
  await global.loadStatus();
  assert.strictEqual(global.canReorderLxPlatforms(), false);
  assert.strictEqual(global.reorderLxPlatformTo("source-b", "kw", 4), false);
  assert.ok(!("LX_SOURCES" in global.collectConfig()));
  assert.deepStrictEqual(global.filterConfigBySchema({ LX_SOURCES: "kw,kg" }), {});
});

test("Schema 过滤与构建指纹：只发送支持键并提示 HTML/API 版本错配", async () => {
  reset();
  global.window.FNMUSIC_WEBUI_BUILD = "static-1";
  enqueue("/app/fnmusic-ext/api/config", { schema: {
    FNMUSIC_LX_AUTO_SWITCH: { kind: "bool" },
  }, webui_build: "static-2", values: {} });
  await global.loadConfig();
  assert.deepStrictEqual(global.filterConfigBySchema({
    FNMUSIC_LX_AUTO_SWITCH: true, FNMUSIC_SEARCH_PROBE: false,
  }), { FNMUSIC_LX_AUTO_SWITCH: true });
  assert.strictEqual(els.get("#webui-build-mismatch").hidden, false);
});

test("音质配置：回填七档官方名称并只提交新键", async () => {
  reset();
  const playLevels = ["standard", "higher", "exhigh", "lossless", "hires", "jymaster", "sky"];
  const downloadLevels = ["app", ...playLevels];
  const playRadios = playLevels.map((value) => Object.assign(stubEl(), { value }));
  const downloadRadios = downloadLevels.map((value) => Object.assign(stubEl(), { value }));
  qsaRegistry.set("input[name=play-quality]", playRadios);
  qsaRegistry.set("input[name=download-quality]", downloadRadios);
  enqueue("/app/fnmusic-ext/api/config", { schema: {
    FNMUSIC_PLAY_QUALITY: { kind: "enum" }, FNMUSIC_DOWNLOAD_QUALITY: { kind: "enum" },
  }, values: {
    FNMUSIC_PLAY_QUALITY: "lossless", FNMUSIC_DOWNLOAD_QUALITY: "app",
  } });
  await global.loadConfig();
  assert.strictEqual(playRadios.find((el) => el.value === "lossless").checked, true);
  assert.strictEqual(downloadRadios.find((el) => el.value === "app").checked, true);
  const values = global.collectConfig();
  assert.strictEqual(values.FNMUSIC_PLAY_QUALITY, "lossless");
  assert.strictEqual(values.FNMUSIC_DOWNLOAD_QUALITY, "app");
  assert.ok(!("FNMUSIC_QUALITY_MODE" in values));
  assert.ok(!("FNMUSIC_DL_QUALITY" in values));
});

test("HTML/CSS：高级洛雪子页、七档官方标签与排序可访问性完整", () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const js = fs.readFileSync(path.join(__dirname, "static", "app.js"), "utf8");
  const labels = ["标准", "较高", "极高", "无损", "Hi-Res", "超清母带", "沉浸声"];
  for (const label of labels) assert.ok(html.includes(label), `缺少官方音质名 ${label}`);
  for (const id of ["lx-auto-switch", "lx-platform-preferred", "lx-source-order-list"]) {
    assert.ok(html.includes(`id="${id}"`), `HTML 缺少 ${id}`);
  }
  assert.ok(html.includes('data-page="lx"'));
  assert.ok(js.includes('draggable="${disabled ? "false" : "true"}"'));
  assert.ok(js.includes("上移") && js.includes("下移"), "排序必须提供键盘可达按钮");
  assert.ok(!js.includes("FNMUSIC_QUALITY_MODE") && !js.includes("FNMUSIC_DL_QUALITY"));
  assert.ok(js.includes('FNMUSIC_LX_AUTO_SWITCH') && js.includes('FNMUSIC_LX_SOURCE_ORDER'));
  // #181：平台显示顺序——可展开的平台列表、键盘可达按钮，且不随自动切换整体禁用
  assert.ok(js.includes('class="lx-platform-list"') && js.includes('class="lx-platform-item"'), "排序卡片需渲染可展开的平台列表");
  assert.ok(js.includes("lx-platform-up") && js.includes("lx-platform-down"), "平台排序必须提供键盘可达按钮");
  assert.ok(js.includes('LX_SOURCES: lxPlatformOrder.join(",")'), "平台顺序随保存提交 LX_SOURCES");
  assert.ok(html.includes("平台显示顺序"), "帮助需说明平台显示顺序");
  assert.ok(!/<div class="card" id="lx-source-order-card" aria-disabled/.test(html), "平台顺序与自动切换无关，卡片不能整体 aria-disabled");
});

test("HTML/CSS 规范：?视觉与触屏规范、大模型页面标题、APP下载音质及LLM卡片完整接口", () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const css = fs.readFileSync(path.join(__dirname, "static", "style.css"), "utf8");

  // 页面标题大模型
  assert.ok(html.includes('<h2><span>大模型</span><button class="help-btn"'), "大模型标题需符合规范");

  // 所有下载音质显示改APP下载音质
  assert.ok(html.includes("APP下载音质"), "需包含 APP下载音质 显示");
  assert.ok(html.includes('aria-label="APP下载音质帮助"'), "帮助按钮 aria-label 需为 APP下载音质帮助");

  // LLM卡片HTML接口与IDs
  const requiredIds = [
    "llm-usage-line",
    "llm-usage-summary",
    "llm-usage-history",
    "llm-usage-refresh",
    "llm-usage-prev",
    "llm-usage-next",
    "llm-usage-page",
  ];
  for (const id of requiredIds) {
    assert.ok(html.includes(`id="${id}"`), `HTML 必须包含 id="${id}"`);
  }
  assert.ok(html.includes('<div id="llm-usage-history"'), "#llm-usage-history 必须为 div 元素");

  // ?视觉22px桌面占28px触屏点击44px
  assert.ok(css.includes("width: 22px"), ".help-btn 需为 22px 视觉大小");
  assert.ok(css.includes("height: 22px"), ".help-btn 需为 22px 视觉大小");
  assert.ok(css.includes("margin: 3px"), ".help-btn 需设置 margin 3px (占 28px 空间)");
  assert.ok(css.includes("width: 44px") && css.includes("height: 44px"), ".help-btn 需具备 44px 触屏点击尺寸");

  // LLM历史表规范
  assert.ok(css.includes(".usage-table"), "需包含 .usage-table 样式");
  assert.ok(css.includes("border-collapse: collapse"), ".usage-table 需 collapse");
  assert.ok(css.includes("tabular-nums"), "数字列需使用 tabular-nums");
});

test("关于页打赏二维码：图片加载失败触发 onerror 时自动隐藏对应项与外层卡片", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/about", {
    ok: true,
    version: "2.11.0c",
    donate: true,
    donate_alipay: true,
    donate_wechat: true,
    logs: [],
  });
  enqueue("/app/fnmusic-ext/api/update-check", { ok: true, has_update: false });
  await global.loadAbout();
  const donateCard = els.get("#about-donate");
  const wechatWrap = els.get("#about-donate-wechat");
  const alipayWrap = els.get("#about-donate-alipay");
  const wechatImg = els.get("#about-donate-wechat-img");
  const alipayImg = els.get("#about-donate-img");
  assert.strictEqual(donateCard.hidden, false);
  assert.strictEqual(wechatWrap.hidden, false);
  assert.strictEqual(alipayWrap.hidden, false);

  // 微信二维码图片加载失败 → 仅隐藏微信项，保留支付宝与外层卡片
  wechatImg.onerror();
  assert.strictEqual(wechatWrap.hidden, true);
  assert.strictEqual(alipayWrap.hidden, false);
  assert.strictEqual(donateCard.hidden, false);

  // 支付宝二维码也加载失败 → 隐藏支付宝项并收起外层卡片
  alipayImg.onerror();
  assert.strictEqual(alipayWrap.hidden, true);
  assert.strictEqual(donateCard.hidden, true);
});

test("有界请求：响应正文卡住也会超时并取消请求", async () => {
  const original = global.fetch;
  let signal;
  global.fetch = async (_, options) => {
    signal = options.signal;
    return { ok: true, json: () => new Promise(() => {}) };
  };
  try {
    const waiting = assert.rejects(Promise.race([
      global.api("/api/config", {}, 20),
      tick(100).then(() => { throw new Error("未受时限约束"); }),
    ]), /超时/);
    await Promise.all([waiting, tick(30)]);
    assert.strictEqual(signal.aborted, true);
  } finally {
    global.fetch = original;
  }
});

test("保存：目录检查立即禁用按钮，重复点击不会发起第二次保存", async () => {
  reset();
  await global.loadConfig();
  qsaRegistry.set("input[name=provider]", [{ value: "musicbox", checked: true }]);
  els.get("#dir-cache").value = "/test/cache";
  enqueue("/app/fnmusic-ext/api/fs-check", { ok: true, exists: true, writable: true });
  const original = global.fetch;
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  global.fetch = async (url, options) => {
    if (String(url).endsWith("/api/fs-check")) {
      assert.strictEqual(els.get("#save-btn").disabled, true);
      await pending;
    }
    return original(url, options);
  };
  try {
    const first = global.saveConfig();
    const second = global.saveConfig();
    release();
    await Promise.all([first, second]);
    assert.strictEqual(fetchCalls.filter((c) => c.method === "PUT").length, 1);
    assert.strictEqual(els.get("#save-btn").disabled, false);
  } finally {
    release();
    global.fetch = original;
  }
});

test("checkActiveConfigJob：页面初始化恢复未完成任务", async () => {
  reset();
  global.CONFIG_JOB_POLL_INTERVAL = 0;
  // 1. 查询活动任务：发现进行中任务
  enqueue("/app/fnmusic-ext/api/config/jobs/active", {
    ok: true,
    active: true,
    job: {
      job_id: "cfg_active_999",
      status: "running",
      progress: 80,
      message: "正在激活洛雪音源...",
    },
  });
  // 2. 轮询至完成
  enqueue("/app/fnmusic-ext/api/config/jobs/cfg_active_999", {
    ok: true,
    job: {
      job_id: "cfg_active_999",
      status: "success",
      progress: 100,
      result: { ok: true, changed: [], actions: [] },
    },
  });
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  enqueue("/app/fnmusic-ext/api/status", { ok: true, current_provider: "none", processes: {} });

  await global.checkActiveConfigJob();

  assert.strictEqual(els.get("#save-btn").disabled, false);
  assert.strictEqual(els.get("#save-btn").textContent, "保存并生效");
  assert.ok(els.get("#toast").textContent.includes("配置已保存生效"));
});

test("HTML/CSS：平台批量测试 UI 入口与表格容器", () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const css = fs.readFileSync(path.join(__dirname, "static", "style.css"), "utf8");
  for (const id of ["platform-test-btn", "platform-test-panel", "platform-test-keyword",
                    "platform-test-concurrency", "platform-test-start", "platform-test-stop",
                    "platform-test-progress-wrap", "platform-test-progress", "platform-test-progress-text",
                    "platform-test-summary", "platform-test-actions", "platform-test-enable-ok",
                    "platform-test-disable-fail", "platform-test-enable-all", "platform-test-disable-all",
                    "platform-test-table", "platform-test-tbody"]) {
    assert.ok(html.includes(`id="${id}"`), `HTML 必须包含 id="${id}"`);
  }
  assert.ok(css.includes(".data-table"), "CSS 必须包含 .data-table 样式");
  assert.ok(css.includes(".progress-bar"), "CSS 必须包含 .progress-bar 样式");
});

test("平台测试：轮询临时失败后继续查询", async () => {
  reset();
  vm.runInThisContext('clearTimeout(platformTestTimer); platformTestJob = {job_id:"retry", status:"running", results:[], progress:{done:0,total:1}};');
  enqueue("/app/fnmusic-ext/api/platforms/test/status", new Error("temporary outage"));
  await global.pollPlatformTestJob();
  assert.ok(els.get("#platform-test-summary").textContent.includes("将重试"));
  assert.ok(vm.runInThisContext("platformTestTimer !== null"));
  enqueue("/app/fnmusic-ext/api/platforms/test/status",
    {ok:true, status:"done", results:[], progress:{done:1,total:1}});
  await global.pollPlatformTestJob();
  assert.strictEqual(els.get("#platform-test-start").disabled, false);
  assert.strictEqual(vm.runInThisContext("platformTestTimer"), null);
});

test("平台测试：停止后迟到的轮询不覆盖状态", async () => {
  reset();
  vm.runInThisContext('platformTestJob = {job_id:"stop", status:"running", results:[], progress:{done:0,total:1}};');
  let release;
  enqueue("/app/fnmusic-ext/api/platforms/test/status", {__rawResponse:true, resp:{
    ok:true, status:200, json:() => new Promise((resolve) => { release = resolve; }),
  }});
  const polling = global.pollPlatformTestJob();
  await tick(0);
  enqueue("/app/fnmusic-ext/api/platforms/test/stop", {ok:true});
  await global.stopPlatformTest();
  release({ok:true, status:"running", results:[], progress:{done:0,total:1}});
  await polling;
  assert.strictEqual(vm.runInThisContext("platformTestJob.status"), "cancelled");
  assert.ok(els.get("#platform-test-summary").textContent.includes("已停止"));
  assert.strictEqual(els.get("#platform-test-start").disabled, false);
});

test("平台测试：停止失败保留任务并允许重试", async () => {
  reset();
  vm.runInThisContext('platformTestJob = {job_id:"stop-fail", status:"running", results:[], progress:{done:0,total:1}};');
  enqueue("/app/fnmusic-ext/api/platforms/test/stop", new Error("unavailable"));
  await global.stopPlatformTest();
  assert.strictEqual(vm.runInThisContext("platformTestJob.status"), "running");
  assert.strictEqual(els.get("#platform-test-stop").disabled, false);
  assert.ok(els.get("#platform-test-summary").textContent.includes("停止失败"));
});

test("平台测试：记录过期恢复开始按钮", async () => {
  reset();
  vm.runInThisContext('platformTestJob = {job_id:"expired", status:"running", results:[], progress:{done:0,total:1}};');
  enqueue("/app/fnmusic-ext/api/platforms/test/status", {__rawResponse:true, resp:{
    ok:false, status:404, json:async () => ({error:"job not found or expired"}),
  }});
  await global.pollPlatformTestJob();
  assert.strictEqual(vm.runInThisContext("platformTestJob.status"), "expired");
  assert.strictEqual(els.get("#platform-test-start").disabled, false);
});

test("洛雪源 CPU 异常：按稳定 ID 显示红标，同名源不串告警", async () => {
  vm.runInThisContext(`
    lxSourceList = [
      {id: "a.js", name: "同名源", url: "file:///data/lxserver/users/source/_open/a.js", active: true},
      {id: "b.js", name: "同名源", url: "file:///data/lxserver/users/source/_open/b.js", active: true},
    ];
    lxSourceOrder = [];
    lxRuntimeSnapshot = {state: "ready", sources: [
      {id: "a.js", name: "同名源", status: "success", runtime_id: "r1", resource_usage: {
        abnormal: true, cpu_percent: 78.4, threshold_percent: 50, required_duration_s: 180,
        high_duration_s: 185, monitoring_status: "ok", runtime_id: "r1",
        detected_at: "2026-01-01T00:00:00Z", reason: "sustained_source_cpu"}},
      {id: "b.js", name: "同名源", status: "success", runtime_id: "r2", resource_usage: {
        abnormal: false, cpu_percent: 2.1, threshold_percent: 50, required_duration_s: 180,
        high_duration_s: 0, monitoring_status: "ok", runtime_id: "r2", detected_at: ""}},
    ]};
    lxCpuAlerts.clear();
    lxRuntimeStatusUnknown = false;
    syncLxCpuAlerts(lxRuntimeSnapshot.sources);
    syncLxSourceOrder();
    renderLxSourceList();
  `);
  const html = els.get("#lx-source-list").innerHTML;
  assert.strictEqual((html.match(/class="lx-cpu-alert"/g) || []).length, 1);
  assert.ok(html.includes('data-cpu-source-id="a.js"'));
  assert.ok(html.includes("资源异常占用"));
  assert.ok(html.includes('aria-label="资源异常占用：同名源，查看判定说明"'));
  assert.ok(!html.includes('data-cpu-source-id="b.js"'));
});

test("洛雪源 CPU 异常：刷新失败保留红标，新运行实例才清除", async () => {
  reset();
  const ready = (runtimeId, abnormal) => ({
    version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: {state: "ready", sources: [{
      id: "a.js", name: "源A", status: "success", runtime_id: runtimeId,
      resource_usage: {abnormal, cpu_percent: abnormal ? 70 : 1,
        threshold_percent: 50, required_duration_s: 180, high_duration_s: abnormal ? 181 : 0,
        monitoring_status: "ok", runtime_id: runtimeId, detected_at: abnormal ? "2026-01-01T00:00:00Z" : ""},
    }]},
  });
  vm.runInThisContext(`lxSourceList = [{id: "a.js", name: "源A", url: "file:///a.js", active: true}];
    lxSourceOrder = []; lxCpuAlerts.clear(); lxRuntimeStatusUnknown = false;`);
  enqueue("/app/fnmusic-ext/api/status", ready("r1", true));
  await global.loadStatus();
  assert.ok(els.get("#lx-source-list").innerHTML.includes('data-cpu-source-id="a.js"'));
  enqueue("/app/fnmusic-ext/api/status", new Error("状态接口超时"));
  await global.loadStatus();
  assert.ok(els.get("#lx-source-list").innerHTML.includes('data-cpu-source-id="a.js"'),
    "刷新失败不能清除已确认的告警");
  enqueue("/app/fnmusic-ext/api/status", ready("r1", false));
  await global.loadStatus();
  assert.ok(els.get("#lx-source-list").innerHTML.includes('data-cpu-source-id="a.js"'),
    "同一运行实例的低载读数不能自动解除告警");
  enqueue("/app/fnmusic-ext/api/status", ready("r2", false));
  await global.loadStatus();
  assert.ok(!els.get("#lx-source-list").innerHTML.includes('data-cpu-source-id="a.js"'),
    "新运行实例应清除旧告警");
});

test("洛雪源 CPU 异常：快照暂时缺源不清标，显式停止才清除", async () => {
  reset();
  vm.runInThisContext(`lxSourceList = [{id: "a.js", name: "源A", url: "file:///a.js", active: true}];
    lxSourceOrder = []; lxCpuAlerts.clear();
    lxCpuAlerts.set("a.js", {sourceId: "a.js", name: "源A", runtimeId: "r1", cpuPercent: 70});
    lxRuntimeStatusUnknown = false;
    renderLxSourceList();`);
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: {state: "ready", sources: []},
  });
  await global.loadStatus();
  assert.ok(els.get("#lx-source-list").innerHTML.includes('data-cpu-source-id="a.js"'),
    "快照暂时缺源不能当作已停用");
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t", current_provider: "lxmusic", processes: {}, services: {},
    lx_source: {state: "ready", sources: [{
      id: "a.js", name: "源A", status: "stopped", process_state: "stopped", runtime_id: "",
      resource_usage: {abnormal: false, monitoring_status: "stopped", runtime_id: ""},
    }]},
  });
  await global.loadStatus();
  assert.ok(!els.get("#lx-source-list").innerHTML.includes('data-cpu-source-id="a.js"'),
    "显式 stopped 状态应清除红标");
});

test("洛雪源 CPU 异常：只有确认成功的停用才清除红标", async () => {
  vm.runInThisContext(`
    lxSourceList = [{id: "a.js", name: "源A", url: "file:///a.js", active: false}];
    lxRuntimeSnapshot = {state: "ready", sources: [
      {id: "a.js", name: "源A", url: "file:///a.js", status: "success"},
      {id: "b.js", name: "源A", url: "file:///b.js", status: "success"},
    ]};
    lxCpuAlerts.clear();
    lxCpuAlerts.set("a.js", {sourceId: "a.js", name: "源A", runtimeId: "r1", cpuPercent: 70});
    lxCpuAlerts.set("b.js", {sourceId: "b.js", name: "源A", runtimeId: "r2", cpuPercent: 60});
  `);
  global.clearLxCpuAlertsAfterSavedConfig({
    complete: false,
    actions: [
      {kind: "lx_activate", op: "deactivate", ok: false, url: "file:///a.js", source: "源A"},
      {kind: "lx_activate", op: "deactivate", ok: true, url: "file:///b.js", source: "源A"},
    ],
  });
  assert.strictEqual(vm.runInThisContext('lxCpuAlerts.has("a.js")'), true,
    "停用结果未确认时不能清除告警");
  assert.strictEqual(vm.runInThisContext('lxCpuAlerts.has("b.js")'), false,
    "同名源只清除确认停用的稳定 ID");
  global.clearLxCpuAlertsAfterSavedConfig({
    complete: true,
    actions: [{kind: "lx_activate", op: "deactivate", ok: true, url: "file:///a.js", source: "源A"}],
  });
  assert.strictEqual(vm.runInThisContext('lxCpuAlerts.has("a.js")'), false,
    "确认停用后清除告警");
});

test("洛雪源 CPU 异常：帮助弹窗复用焦点往返并在重绘后改绑按钮", async () => {
  const template = stubEl();
  template.dataset.helpId = "lx-source-cpu";
  global.helpTemplates = [template];
  els.get("#help-modal").hidden = true;
  vm.runInThisContext(`
    lxSourceList = [{id: "a.js", name: "源A", url: "file:///a.js", active: true}];
    lxSourceOrder = [];
    lxRuntimeSnapshot = {state: "ready", sources: [{id: "a.js", name: "源A", status: "success",
      resource_usage: {abnormal: true, cpu_percent: 80, threshold_percent: 50,
        required_duration_s: 180, high_duration_s: 181, monitoring_status: "ok",
        runtime_id: "r1", detected_at: "2026-01-01T00:00:00Z"}}]};
    lxCpuAlerts.clear();
    syncLxCpuAlerts(lxRuntimeSnapshot.sources);
  `);
  const trigger = stubEl();
  trigger.getAttribute = () => "查看资源异常占用";
  const item = vm.runInThisContext("lxSourceList[0]");
  global.openLxCpuHelp(item, trigger);
  assert.strictEqual(els.get("#help-modal").hidden, false);
  assert.strictEqual(els.get("#help-title").textContent, "资源异常占用");
  assert.strictEqual(vm.runInThisContext("lxCpuHelpSourceId"), "a.js");
  global.closeHelp();
  assert.strictEqual(document.activeElement, trigger);

  const replacement = stubEl();
  replacement.dataset.cpuSourceId = "a.js";
  const list = els.get("#lx-source-list");
  list.querySelectorAll = (selector) => selector === ".lx-cpu-alert" ? [replacement] : [];
  vm.runInThisContext(`$("#help-modal").hidden = false; lxCpuHelpSourceId = "a.js"; helpReturnFocus = null;
    renderLxSourceList();`);
  assert.strictEqual(vm.runInThisContext("helpReturnFocus"), replacement);
  vm.runInThisContext(`$("#help-modal").hidden = true; lxCpuHelpSourceId = "";`);
});

test("扫描状态展示：outcome 码映射与墙钟时间渲染", () => {
  // 友好文案映射
  assert.strictEqual(global.scanOutcomeText("ok"), "扫描成功");
  assert.strictEqual(global.scanOutcomeText("admin_120001"), "管理员登录失败（120001）");
  assert.strictEqual(global.scanOutcomeText("http_500"), "官方响应 HTTP 500");
  assert.strictEqual(global.scanOutcomeText("business_unconfirmed"), "官方业务码未确认");
  assert.strictEqual(global.scanOutcomeText("exception"), "发送异常");
  assert.strictEqual(global.scanOutcomeText("some_new_code"), "some_new_code");
  assert.strictEqual(global.scanOutcomeText(""), "");
  // 时间格式化：非法值返回空，合法值形如 2026-11-21 13:45:32
  assert.strictEqual(global.formatScanTime(0), "");
  assert.strictEqual(global.formatScanTime("abc"), "");
  assert.match(global.formatScanTime(1795238086.97), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
  // 行文案：成功带时间、失败带原因与时间、无结果显示占位
  const line = global.scanStatusLine({ scan_status: "ok", scan_last_at: 1795238086.97 });
  assert.ok(line.startsWith("扫描成功 · ") && /\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(line));
  const failed = global.scanStatusLine({ scan_status: "admin_120001", scan_last_at: 1795238086.97 });
  assert.ok(failed.startsWith("扫描失败：管理员登录失败（120001） · "));
  const bare = global.scanStatusLine({ scan_status: "exception", scan_last_at: 0 });
  assert.strictEqual(bare, "扫描失败：发送异常");
  assert.strictEqual(global.scanStatusLine({}), "尚无结果");
  assert.strictEqual(global.scanStatusLine({ scan_status: "running" }), "扫描进行中…");
  assert.strictEqual(global.scanStatusLine({ scan_status: "pending" }), "等待扫描…");
  assert.strictEqual(global.scanStatusLine({ scan_status: "ok", scan_last_at: 1e20 }), "扫描成功");
});

/* ------------------------------------------------ 按用户保存：目录改名提示 */
const USER_STORAGE_PATH = "/app/fnmusic-ext/api/maintenance/user-storage";

test("按用户保存：开关关闭也显示目录改名结果，冲突路径被转义", async () => {
  reset();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}};");
  els.get("#tee-save-by-user").checked = false;
  enqueue(USER_STORAGE_PATH, {
    ok: true, enabled: false, global_root: "/music", layout: "flat", admin_configured: true,
    users: [{ guid: "u1", name: "张三", role: "admin", root: "/music/users/张三.1a2b3c4d" }],
    stale_user_guids: [],
    dir_migration: {
      migrated: [{ guid: "u1", from: "/music/users/0f1e2d3c4b5a6978", to: "/music/users/张三.1a2b3c4d" }],
      conflicts: ["/music/users/<img onerror=1>"], rewritten_refs: 3, scan_requested: true,
    },
  });
  await global.loadUserStorage();

  const html = els.get("#user-storage-stale").innerHTML;
  assert.ok(html.includes("升级后已把 1 个用户目录改为「用户名.标识」命名"), html);
  assert.ok(html.includes("已自动请求飞牛音乐重新扫描曲库"), html);
  assert.ok(html.includes("未能自动改名"), html);
  assert.ok(html.includes("&lt;img onerror=1&gt;") && !html.includes("<img onerror=1>"), html);
});

test("按用户保存：未排入扫描时提示手动重扫，且排在失效用户提示之前", async () => {
  reset();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}};");
  els.get("#tee-save-by-user").checked = true;
  enqueue(USER_STORAGE_PATH, {
    ok: true, enabled: true, global_root: "/music", layout: "flat", admin_configured: false,
    users: [{ guid: "u1", name: "张三", role: "admin", root: "/music/users/张三.1a2b3c4d" }],
    stale_user_guids: ["old-user"],
    dir_migration: {
      migrated: [{ guid: "u1", from: "/music/users/0f1e2d3c4b5a6978", to: "/music/users/张三.1a2b3c4d" }],
      conflicts: [], rewritten_refs: 0, scan_requested: false,
    },
  });
  await global.loadUserStorage();

  const html = els.get("#user-storage-stale").innerHTML;
  assert.ok(html.includes("请手动在飞牛音乐中重新扫描曲库"), html);
  assert.ok(html.includes("以下配置对应的用户已不在飞牛音乐中"), html);
  assert.ok(html.indexOf("升级后已把 1 个") < html.indexOf("以下配置对应的用户"), html);
});

test("按用户保存：本次未改名的目录单独提示，不算冲突", async () => {
  reset();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}};");
  els.get("#tee-save-by-user").checked = false;
  enqueue(USER_STORAGE_PATH, {
    ok: true, enabled: false, global_root: "/music", layout: "flat",
    users: [{ guid: "u1", name: "张三", root: "/music/users/0f1e2d3c4b5a6978" }], stale_user_guids: [],
    dir_migration: {
      migrated: [], conflicts: [], deferred: ["/music/users/0f1e2d3c4b5a6978 <b>"],
      rewritten_refs: 0, scan_requested: false,
    },
  });
  await global.loadUserStorage();

  const html = els.get("#user-storage-stale").innerHTML;
  assert.ok(html.includes("有 1 个用户目录本次未改名"), html);
  assert.ok(html.includes("飞牛音乐运行后重启本扩展"), html);
  assert.ok(!html.includes("未能自动改名"), html);
  assert.ok(html.includes("0f1e2d3c4b5a6978 &lt;b&gt;") && !html.includes("<b>"), html);
});

test("按用户保存：本次启动没有改名时不显示改名提示", async () => {
  reset();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}};");
  els.get("#tee-save-by-user").checked = true;
  enqueue(USER_STORAGE_PATH, {
    ok: true, enabled: true, global_root: "/music", layout: "flat",
    users: [{ guid: "u1", name: "张三", root: "/music/users/张三.1a2b3c4d" }], stale_user_guids: [],
    dir_migration: { migrated: [], conflicts: [], deferred: [], rewritten_refs: 0, scan_requested: false },
  });
  await global.loadUserStorage();

  assert.strictEqual(els.get("#user-storage-stale").innerHTML, "");
});

test("按用户保存：后台检查中与网络挂载跳过时给出对应提示并转义路径", async () => {
  reset();
  vm.runInThisContext("configSchema={FNMUSIC_TEE_SAVE_BY_USER:{}};");
  els.get("#tee-save-by-user").checked = true;
  enqueue(USER_STORAGE_PATH, {
    ok: true, enabled: true, global_root: "/vol02/cloud", layout: "flat",
    users: [{ guid: "u1", name: "张三", root: "/vol02/cloud/users/0f1e2d3c4b5a6978" }],
    stale_user_guids: [],
    dir_migration: { running: true, migrated: [], conflicts: [], deferred: [], skipped_remote: [] },
  });
  await global.loadUserStorage();
  assert.ok(els.get("#user-storage-stale").innerHTML.includes("正在后台检查"), "running 状态应提示后台检查中");

  reset();
  enqueue(USER_STORAGE_PATH, {
    ok: true, enabled: true, global_root: "/vol02/cloud", layout: "flat",
    users: [{ guid: "u1", name: "张三", root: "/vol02/cloud/users/0f1e2d3c4b5a6978" }],
    stale_user_guids: [],
    dir_migration: {
      running: false, migrated: [], conflicts: [], deferred: [],
      skipped_remote: ["/vol02/cloud/users/<script>bad</script>"],
      rewritten_refs: 0, scan_requested: false,
    },
  });
  await global.loadUserStorage();
  const html = els.get("#user-storage-stale").innerHTML;
  assert.ok(html.includes("网络挂载"), html);
  assert.ok(html.includes("已跳过 1 个"), html);
  assert.ok(!html.includes("warning"), "跳过网络挂载不应显示红色警告样式");
  assert.ok(html.includes("&lt;script&gt;bad&lt;/script&gt;") && !html.includes("<script>bad"), html);
});

test("loadStatus：musicdl 可达但搜索健康为 warn 时，概览改黄点并写明原因", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t",
    current_provider: "musicdl",
    processes: { musicdl: { state: "RUNNING" }, webui: { state: "RUNNING" } },
    services: { musicdl: { reachable: true, detail: {}, search: {
      level: "warn", note: "最近一次搜索异常：咪咕 搜索超时 <script>alert(1)</script>",
    } } },
    lx_source: null,
    previews: {},
  });
  await global.loadStatus();
  const svcHtml = els.get("#ov-services").innerHTML;
  assert.ok(svcHtml.includes("dot warn"), "搜索异常应显示黄点");
  assert.ok(svcHtml.includes("咪咕 搜索超时"), "应写明是哪个平台、什么原因");
  assert.ok(!svcHtml.includes("：正常"), "搜索异常时不应仍显示正常");
  assert.ok(!svcHtml.includes("<script>"), "搜索健康文案必须 HTML 转义");
});

test("loadStatus：musicdl 搜索健康为 ok、idle 或字段缺失时，保持原有绿色「正常」", async () => {
  const base = {
    version: "t", current_provider: "musicdl",
    processes: { musicdl: { state: "RUNNING" }, webui: { state: "RUNNING" } },
    lx_source: null, previews: {},
  };
  for (const search of [undefined, { level: "ok", note: "搜索正常：酷我 5 首" }, { level: "idle", note: "" }]) {
    reset();
    const musicdl = { reachable: true, detail: {} };
    if (search) musicdl.search = search;
    enqueue("/app/fnmusic-ext/api/status", { ...base, services: { musicdl } });
    await global.loadStatus();
    const svcHtml = els.get("#ov-services").innerHTML;
    assert.strictEqual(
      svcHtml, '<span class="state-line"><span class="dot ok"></span>musicdl：正常</span>');
    assert.ok(!svcHtml.includes("dot warn"), "非 warn 等级不得出现黄点");
  }
});

test("搜索结果显示来源：HTML 结构、默认勾选、标脏提交与旧后端兼容", async () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const searchSection = html.split('id="page-search"')[1].split("</section>")[0];
  assert.ok(searchSection.includes('id="search-show-source"'), "搜索设置页应包含 #search-show-source 开关");
  const help = html.match(/<template data-help-id="search">[\s\S]*?<\/template>/);
  assert.ok(help && help[0].includes("搜索结果显示来源"), "搜索设置帮助需说明来源前缀开关");

  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {}, schema: { FNMUSIC_SEARCH_SHOW_SOURCE: { kind: "bool" } } });
  await global.loadConfig();
  assert.strictEqual(els.get("#search-show-source").disabled, false);
  assert.strictEqual(els.get("#search-show-source").checked, true);

  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: { FNMUSIC_SEARCH_SHOW_SOURCE: "false" },
    schema: { FNMUSIC_SEARCH_SHOW_SOURCE: { kind: "bool" } },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#search-show-source").checked, false);

  els.get("#save-bar").classList.remove("show");
  els.get("#search-show-source").checked = true;
  await els.get("#search-show-source").dispatch("change");
  assert.strictEqual(els.get("#save-bar").classList.contains("show"), true);
  assert.strictEqual(global.collectConfig().FNMUSIC_SEARCH_SHOW_SOURCE, true);

  // 旧后端缺少 schema 时禁用且不提交未知键
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: {} });
  await global.loadConfig();
  assert.strictEqual(els.get("#search-show-source").disabled, true);
  assert.ok(!("FNMUSIC_SEARCH_SHOW_SOURCE" in global.collectConfig()));
});

test("大模型超时：HTML 结构、schema 回填、校验、标脏与旧后端兼容", async () => {
  const html = fs.readFileSync(path.join(__dirname, "static", "index.html"), "utf8");
  const llmSection = html.split('id="page-llm"')[1].split("</section>")[0];
  assert.ok(llmSection.includes('id="llm-timeout" type="number" min="5" max="180" step="any" value="60"'), "大模型超时默认 60 秒，上限放宽到 180 秒（issue #182）");
  assert.ok(llmSection.includes('id="llm-test"'), "大模型页应包含 #llm-test 测试按钮");
  assert.ok(llmSection.includes('id="llm-test-report"'), "大模型页应包含 #llm-test-report 报告区");
  const help = html.match(/<template data-help-id="llm">[\s\S]*?<\/template>/);
  assert.ok(help && help[0].includes("5–180 秒") && help[0].includes("大模型测试"), "帮助应说明超时与测试按钮");
  assert.ok(help[0].includes("默认 60 秒") && help[0].includes("模型响应慢时可以调大"), "帮助应说明超时可调大（issue #182）");

  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: {},
    schema: { FNMUSIC_LLM_TIMEOUT_S: { kind: "float", min: 5, max: 180 } },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-timeout").value, "60");
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_TIMEOUT_S, 60);

  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: { FNMUSIC_LLM_TIMEOUT_S: "20" },
    schema: { FNMUSIC_LLM_TIMEOUT_S: { kind: "float", min: 5, max: 180 } },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-timeout").value, "20");
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_TIMEOUT_S, 20);

  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: { FNMUSIC_LLM_TIMEOUT_S: "45" },
    schema: { FNMUSIC_LLM_TIMEOUT_S: { kind: "float", min: 5, max: 180 } },
  });
  await global.loadConfig();
  global.clearDirty();
  assert.strictEqual(els.get("#llm-timeout").disabled, false);
  assert.strictEqual(els.get("#llm-timeout").value, "45");
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_TIMEOUT_S, 45);

  // 超时及折叠区内其他高级字段输入/切换均需标脏
  for (const [sel, ev] of [
    ["#llm-timeout", "input"],
    ["#llm-max-tokens", "input"],
    ["#llm-daily-limit", "input"],
    ["#llm-extra-body", "input"],
    ["#llm-protocol", "change"],
  ]) {
    global.clearDirty();
    els.get(sel).dispatch(ev);
    assert.strictEqual(els.get("#save-bar").classList.contains("show"), true, sel);
  }

  for (const bad of ["", "4.9", "180.1", "20abc", "NaN", "Infinity"]) {
    els.get("#llm-timeout").value = bad;
    assert.throws(() => global.collectConfig(), /单次请求超时必须是 5–180 秒的数字/, bad);
  }
  els.get("#llm-timeout").value = "120";
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_TIMEOUT_S, 120, "60 秒以上应可保存（issue #182）");
  els.get("#llm-timeout").value = "35.5";
  assert.strictEqual(global.collectConfig().FNMUSIC_LLM_TIMEOUT_S, 35.5);
  // 「大模型测试」浏览器端等待须覆盖 180 秒上限并留余量，否则慢模型先被前端掐断
  assert.ok(src.includes("}, 210000);"), "大模型测试浏览器端等待应比 195 秒通道超时多留 15 秒");

  // 旧后端缺 schema 时禁用且不提交未知键
  reset();
  enqueue("/app/fnmusic-ext/api/config", { values: { FNMUSIC_LLM_TIMEOUT_S: "30" } });
  await global.loadConfig();
  assert.strictEqual(els.get("#llm-timeout").disabled, true);
  assert.ok(!("FNMUSIC_LLM_TIMEOUT_S" in global.collectConfig()));
});

test("大模型测试按钮：成功、失败与超时报告渲染（含 XSS 转义、未保存提示与用量刷新）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    values: { FNMUSIC_LLM_TIMEOUT_S: "45" },
    schema: { FNMUSIC_LLM_TIMEOUT_S: { kind: "float" } },
  });
  await global.loadConfig();
  global.clearDirty();

  enqueue("/app/fnmusic-ext/api/maintenance/llm-test", {
    ok: true,
    within_timeout: true,
    elapsed_s: 31.2,
    elapsed_ms: 31200,
    timeout_s: 45,
    stage: "ok",
    phase_label: "完整链路通过",
    reason: "ok",
    usage: { prompt: 120, completion: 380, reasoning: 100, total: 500, unknown: false },
    parsed: { json_valid: true, candidate_count: 10, sample: ["晴天 - 周杰伦", "歌<script>alert(1)</script> - 测试"] },
    config: { protocol: "chat", model: "THUDM/GLM-4-9B-0414", max_tokens: 8192 },
    budget_warning: "当前单次超时（45 秒）大于每日推荐默认总预算（40 秒）",
  });
  enqueue("/app/fnmusic-ext/api/llm/usage", { ok: true, usage: { prompt: 120, completion: 380, total: 500, requests: 1, dailyLimit: 1000000 } });

  await els.get("#llm-test").dispatch("click");
  const report = els.get("#llm-test-report");
  assert.strictEqual(report.hidden, false);
  assert.strictEqual(report.className, "report ok");
  assert.ok(report.innerHTML.includes("在超时内返回"), report.innerHTML);
  assert.ok(report.innerHTML.includes("31.2 秒"), report.innerHTML);
  assert.ok(report.innerHTML.includes("输入 120 / 输出 380（含推理 100） / 总计 500"), report.innerHTML);
  assert.ok(report.innerHTML.includes("共 10 首候选"), report.innerHTML);
  assert.ok(report.innerHTML.includes("歌&lt;script&gt;alert(1)&lt;/script&gt;") && !report.innerHTML.includes("<script>"), report.innerHTML);
  assert.ok(report.innerHTML.includes("预算提示"), report.innerHTML);
  assert.strictEqual(els.get("#llm-test").disabled, false);
  assert.ok(fetchCalls.some((c) => c.path === "/app/fnmusic-ext/api/llm/usage"));

  // 未保存更改 + 读取响应超时失败场景
  els.get("#llm-model").dispatch("input");
  enqueue("/app/fnmusic-ext/api/maintenance/llm-test", {
    ok: false,
    within_timeout: false,
    elapsed_s: 20.01,
    elapsed_ms: 20010,
    timeout_s: 20,
    stage: "read_timeout",
    phase_label: "读取响应超时",
    reason: "timeout",
    detail: "读取响应超时（配置 20 秒）<img onerror=1>",
    usage: null,
    parsed: { json_valid: false, candidate_count: 0, sample: [] },
    config: { protocol: "chat", model: "old-model", max_tokens: 8192 },
    budget_warning: "",
  });
  await els.get("#llm-test").dispatch("click");
  assert.strictEqual(report.className, "report fail");
  assert.ok(report.innerHTML.includes("读取响应超时"), report.innerHTML);
  assert.ok(report.innerHTML.includes("已超时"), report.innerHTML);
  assert.ok(report.innerHTML.includes("当前表单有未保存修改"), report.innerHTML);
  assert.ok(report.innerHTML.includes("&lt;img onerror=1&gt;") && !report.innerHTML.includes("<img onerror=1>"), report.innerHTML);
});

test("缓存清理表单：数值随开关启用，最后一项不能取消", () => {
  reset();
  vm.runInThisContext(`
    configSchema = {
      FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED: {},
      FNMUSIC_PLAYBACK_CACHE_MAX_MB: {},
      FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED: {},
      FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS: {},
    };
    configValues = {
      FNMUSIC_CACHE_DIR: "",
      FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED: "true",
      FNMUSIC_PLAYBACK_CACHE_MAX_MB: "512",
      FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED: "true",
      FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS: "14",
    };
    dirty = false;
    $("#dir-cache").value = "";
    $("#pb-cache-size-enabled").checked = true;
    $("#pb-cache-age-enabled").checked = true;
    updatePlaybackCacheForm();
  `);
  assert.strictEqual(els.get("#pb-cache-max-mb").disabled, false);
  assert.strictEqual(els.get("#pb-cache-age-days").disabled, false);
  assert.strictEqual(els.get("#pb-cache-size-enabled").disabled, false);
  assert.strictEqual(els.get("#pb-cache-age-enabled").disabled, false);
  assert.strictEqual(els.get("#pb-cache-clear").disabled, false);

  vm.runInThisContext(`
    $("#pb-cache-size-enabled").checked = false;
    updatePlaybackCacheForm();
  `);
  assert.strictEqual(els.get("#pb-cache-max-mb").disabled, true);
  assert.strictEqual(els.get("#pb-cache-age-days").disabled, false);
  assert.strictEqual(els.get("#pb-cache-age-enabled").disabled, true);
  assert.strictEqual(els.get("#pb-cache-size-enabled").disabled, false);

  vm.runInThisContext(`dirty = true; updatePlaybackCacheForm();`);
  assert.strictEqual(els.get("#pb-cache-clear").disabled, true);
  vm.runInThisContext(`dirty = false; $("#dir-cache").value = "/new/cache"; updatePlaybackCacheForm();`);
  assert.strictEqual(els.get("#pb-cache-clear").disabled, true);
});

test("公共歌单加入网易内容：musicdl/洛雪下自动开启常驻并允许显式关闭（issue #179）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_NETEASE_ENABLED: {},
      FNMUSIC_MUSICDL_ENABLED: {},
      FNMUSIC_LX_ENABLED: {},
      FNMUSIC_ONLINE_SOURCES: {},
      FNMUSIC_NETEASE_PLAYLIST_RESIDENT: {},
      FNMUSIC_NETEASE_MY_PLAYLISTS: {},
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: {},
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {},
    },
    values: {
      FNMUSIC_MUSICDL_ENABLED: "true",
      FNMUSIC_NETEASE_ENABLED: "false",
      FNMUSIC_LX_ENABLED: "false",
      FNMUSIC_ONLINE_SOURCES: "KuwoMusicClient",
      FNMUSIC_NETEASE_PLAYLIST_RESIDENT: "false",
      FNMUSIC_NETEASE_MY_PLAYLISTS: "false",
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: "[]",
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: "{}",
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ok: true,
    users: [{ guid: "u1", name: "甲" }],
    public_playlists_by_user: {},
  });
  await global.loadConfig();

  assert.strictEqual(els.get("#netease-playlist-resident").checked, false);
  assert.strictEqual(els.get("#public-netease-resident").checked, false);
  assert.strictEqual(els.get("#public-resident-row").hidden, true);
  assert.strictEqual(els.get("#netease-playlists-card").hidden, true);

  assert.strictEqual(global.setPublicSelection({
    provider: "musicbox",
    source: "netease",
    kind: "playlist",
    id: "12345",
    name: "网易精选",
  }, true), true);

  assert.strictEqual(els.get("#netease-playlist-resident").checked, true);
  assert.strictEqual(els.get("#public-netease-resident").checked, true);
  assert.strictEqual(els.get("#public-resident-row").hidden, false);
  assert.strictEqual(els.get("#netease-playlists-card").hidden, false);
  assert.strictEqual(global.collectConfig().FNMUSIC_NETEASE_PLAYLIST_RESIDENT, true);

  // 用户在公共歌单区显式取消勾选常驻后，不得再次自动强开
  els.get("#public-netease-resident").checked = false;
  els.get("#public-netease-resident").dispatch("change");
  assert.strictEqual(els.get("#netease-playlist-resident").checked, false);
  assert.strictEqual(els.get("#public-resident-row").hidden, false);
  assert.strictEqual(global.collectConfig().FNMUSIC_NETEASE_PLAYLIST_RESIDENT, false);

  assert.strictEqual(global.setPublicSelection({
    provider: "musicbox",
    source: "netease",
    kind: "chart",
    id: "3778678",
    name: "热歌榜",
  }, true), true);
  assert.strictEqual(els.get("#netease-playlist-resident").checked, false);
});

test("公共歌单已含网易内容但常驻关闭：仍显示公共区常驻开关便于恢复（issue #179）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_NETEASE_ENABLED: {},
      FNMUSIC_MUSICDL_ENABLED: {},
      FNMUSIC_LX_ENABLED: {},
      FNMUSIC_ONLINE_SOURCES: {},
      FNMUSIC_NETEASE_PLAYLIST_RESIDENT: {},
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: {},
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: {},
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: {},
    },
    values: {
      FNMUSIC_MUSICDL_ENABLED: "true",
      FNMUSIC_NETEASE_ENABLED: "false",
      FNMUSIC_LX_ENABLED: "false",
      FNMUSIC_ONLINE_SOURCES: "KuwoMusicClient",
      FNMUSIC_NETEASE_PLAYLIST_RESIDENT: "false",
      FNMUSIC_PUBLIC_PLAYLISTS_ENABLED: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL: "true",
      FNMUSIC_PUBLIC_PLAYLISTS_SELECTION: JSON.stringify([
        { provider: "musicbox", source: "netease", kind: "chart", id: "3778678", name: "热歌榜" },
      ]),
      FNMUSIC_PUBLIC_PLAYLISTS_BY_USER: "{}",
    },
  });
  enqueue("/app/fnmusic-ext/api/maintenance/music-users", {
    ok: true,
    users: [{ guid: "u1", name: "甲" }],
    public_playlists_by_user: {},
  });
  await global.loadConfig();

  assert.strictEqual(els.get("#public-resident-row").hidden, false);
  assert.strictEqual(els.get("#public-netease-resident").checked, false);
  assert.strictEqual(els.get("#netease-playlists-card").hidden, false);

  els.get("#public-netease-resident").checked = true;
  els.get("#public-netease-resident").dispatch("change");
  assert.strictEqual(els.get("#netease-playlist-resident").checked, true);
  assert.strictEqual(global.collectConfig().FNMUSIC_NETEASE_PLAYLIST_RESIDENT, true);
});

test("扫描管理员：未改动时不提交凭据，静默自动填充成对提交，清除同时清空账号密码（issue #177）", async () => {
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_SCAN_ADMIN_USERNAME: {},
      FNMUSIC_SCAN_ADMIN_PASSWORD: {},
      FNMUSIC_SCAN_ADMIN_DEVICE_ID: {},
      FNMUSIC_WEB_SEARCH_RESULT_LIMIT: {},
    },
    scan_admin_password_configured: false,
    values: {
      FNMUSIC_SCAN_ADMIN_USERNAME: "",
      FNMUSIC_SCAN_ADMIN_PASSWORD: "",
      FNMUSIC_SCAN_ADMIN_DEVICE_ID: "",
      FNMUSIC_WEB_SEARCH_RESULT_LIMIT: "50",
    },
  });
  await global.loadConfig();

  assert.strictEqual(els.get("#scan-admin-username").readOnly, true);
  assert.strictEqual(els.get("#scan-admin-password").readOnly, true);
  assert.strictEqual(els.get("#scan-admin-device-id").readOnly, true);

  els.get("#search-web-limit").value = "80";
  els.get("#search-web-limit").dispatch("input");
  let cfg = global.collectConfig();
  assert.strictEqual("FNMUSIC_SCAN_ADMIN_USERNAME" in cfg, false);
  assert.strictEqual("FNMUSIC_SCAN_ADMIN_PASSWORD" in cfg, false);
  assert.strictEqual("FNMUSIC_SCAN_ADMIN_DEVICE_ID" in cfg, false);

  // 模拟浏览器自动填充同时改写两个框但未触发 input 事件
  els.get("#scan-admin-username").value = "admin";
  els.get("#scan-admin-password").value = "secret-pass";
  cfg = global.collectConfig();
  assert.strictEqual(cfg.FNMUSIC_SCAN_ADMIN_USERNAME, "admin");
  assert.strictEqual(cfg.FNMUSIC_SCAN_ADMIN_PASSWORD, "secret-pass");

  els.get("#scan-admin-username").dispatch("focus");
  assert.strictEqual(els.get("#scan-admin-username").readOnly, false);

  // 已配置状态下点击「清除已保存凭据」应同时清空用户名与密码
  reset();
  enqueue("/app/fnmusic-ext/api/config", {
    schema: {
      FNMUSIC_SCAN_ADMIN_USERNAME: {},
      FNMUSIC_SCAN_ADMIN_PASSWORD: {},
      FNMUSIC_SCAN_ADMIN_DEVICE_ID: {},
    },
    scan_admin_password_configured: true,
    values: {
      FNMUSIC_SCAN_ADMIN_USERNAME: "admin",
      FNMUSIC_SCAN_ADMIN_PASSWORD: "",
      FNMUSIC_SCAN_ADMIN_DEVICE_ID: "dev-1",
    },
  });
  await global.loadConfig();
  assert.strictEqual(els.get("#scan-admin-username").value, "admin");
  assert.strictEqual(els.get("#scan-admin-password-clear").disabled, false);

  els.get("#scan-admin-password-clear").dispatch("click");
  assert.strictEqual(els.get("#scan-admin-username").value, "");
  assert.strictEqual(els.get("#scan-admin-password").value, "");
  cfg = global.collectConfig();
  assert.strictEqual(cfg.FNMUSIC_SCAN_ADMIN_USERNAME, "");
  assert.strictEqual(cfg.FNMUSIC_SCAN_ADMIN_PASSWORD, "");
});

test("第三方音乐源：/api/sources 渲染卡片与设置面板、切换提交权威键、装/卸自动刷新", async () => {
  reset();
  const plugin = {
    id: "qqmusic", kind: "plugin", builtin: false, name: "QQ 音乐", version: "0.1.0",
    description: "示例源", selectable: true, error: "",
    settings: [
      { key: "PLUGIN_QQ_CACHE_DIR", kind: "str", label: "缓存目录", default: "" },
      { key: "PLUGIN_QQ_TOKEN", kind: "secret", label: "令牌", default: "" },
      { key: "PLUGIN_QQ_TIMEOUT", kind: "int", label: "超时", default: "10" },
      { key: "PLUGIN_QQ_DEBUG", kind: "bool", label: "调试", default: "false" },
      { key: "PLUGIN_QQ_MODE", kind: "enum", label: "模式", values: ["a", "b"], default: "a" },
    ],
  };
  const builtins = [
    { id: "lxmusic", builtin: true, name: "洛雪自定义源" },
    { id: "musicdl", builtin: true, name: "musicdl 聚合音源" },
    { id: "netease", builtin: true, name: "网易云音乐" },
  ];
  enqueue("/app/fnmusic-ext/api/config", {
    values: {
      FNMUSIC_SOURCE: "qqmusic",
      FNMUSIC_MUSICDL_ENABLED: "false", FNMUSIC_NETEASE_ENABLED: "false", FNMUSIC_LX_ENABLED: "false",
      PLUGIN_QQ_CACHE_DIR: "/vol1/cache", PLUGIN_QQ_TOKEN: "", PLUGIN_QQ_TIMEOUT: "30",
      PLUGIN_QQ_DEBUG: "true", PLUGIN_QQ_MODE: "b",
    },
    schema: {
      FNMUSIC_SOURCE: { kind: "source_id" },
      PLUGIN_QQ_CACHE_DIR: { kind: "str" }, PLUGIN_QQ_TOKEN: { kind: "secret" },
      PLUGIN_QQ_TIMEOUT: { kind: "int" }, PLUGIN_QQ_DEBUG: { kind: "bool" },
      PLUGIN_QQ_MODE: { kind: "enum", values: ["a", "b"] },
    },
    sources: [...builtins, plugin],
    sources_revision: "rev-1",
  });
  await global.loadConfig();
  const cards = els.get("#plugin-cards").innerHTML;
  assert.ok(cards.includes('data-plugin-provider="qqmusic"'), "插件卡片必须渲染");
  assert.ok(cards.includes("QQ 音乐"), "插件名称必须显示");
  const panels = els.get("#plugin-panels").innerHTML;
  assert.ok(panels.includes("PLUGIN_QQ_CACHE_DIR") && panels.includes("QQ 音乐 设置"));
  assert.strictEqual(els.get("#plugin-setting-PLUGIN_QQ_CACHE_DIR").value, "/vol1/cache");
  assert.strictEqual(els.get("#plugin-setting-PLUGIN_QQ_TOKEN").value, "", "密钥不回显");
  assert.strictEqual(els.get("#plugin-setting-PLUGIN_QQ_TIMEOUT").value, "30");
  assert.strictEqual(els.get("#plugin-setting-PLUGIN_QQ_DEBUG").checked, true);
  assert.strictEqual(els.get("#plugin-setting-PLUGIN_QQ_MODE").value, "b");
  assert.strictEqual(vm.runInThisContext("PROVIDER_LABEL.qqmusic"), "QQ 音乐");
  assert.strictEqual(vm.runInThisContext('providerFromValues({ FNMUSIC_SOURCE: "qqmusic" })'), "qqmusic");
  assert.strictEqual(vm.runInThisContext('providerFromValues({ FNMUSIC_SOURCE: "netease" })'), "musicbox");
  assert.strictEqual(vm.runInThisContext('providerFromValues({ FNMUSIC_NETEASE_ENABLED: "true" })'), "musicbox");

  // 模拟用户选中插件卡片
  qsaRegistry.set("input[name=provider]", [{ value: "qqmusic", checked: true }]);
  const values = global.collectConfig();
  assert.strictEqual(values.FNMUSIC_SOURCE, "qqmusic");
  assert.strictEqual(values.FNMUSIC_NETEASE_ENABLED, false);
  assert.strictEqual(values.PLUGIN_QQ_CACHE_DIR, "/vol1/cache");
  assert.strictEqual(values.PLUGIN_QQ_TIMEOUT, 30);
  assert.strictEqual(values.PLUGIN_QQ_DEBUG, true);
  assert.strictEqual(values.PLUGIN_QQ_MODE, "b");
  assert.ok(!("PLUGIN_QQ_TOKEN" in values), "留空的密钥不提交，保持已保存值");
  els.get("#plugin-setting-PLUGIN_QQ_TOKEN").value = "new-token";
  assert.strictEqual(global.collectConfig().PLUGIN_QQ_TOKEN, "new-token");

  // 状态轮询发现 sources_revision 变化：重载 /api/sources 并隐藏已卸载的插件
  reset();
  qsaRegistry.delete("input[name=provider]");
  enqueue("/app/fnmusic-ext/api/status", {
    version: "t", current_provider: "musicbox", processes: {}, services: {},
    sources_revision: "rev-2",
  });
  enqueue("/app/fnmusic-ext/api/sources", {
    ok: true, current: "musicbox", revision: "rev-2", sources: builtins, schema: {},
  });
  await global.loadStatus();
  assert.ok(fetchCalls.some((c) => c.path === "/app/fnmusic-ext/api/sources"));
  assert.ok(!els.get("#plugin-cards").innerHTML.includes("qqmusic"), "卸载后卡片自动隐藏");
  assert.ok(!els.get("#plugin-panels").innerHTML.includes("qqmusic"));
});

test("第三方音乐源：点选未启用的卡片不拉起进程，直接提示保存后生效", async () => {
  reset();
  // 已保存的音源是 musicdl；用户点选未启用的第三方音乐源
  vm.runInThisContext('PROVIDER_LABEL.qqmusic = "QQ 音乐"; configValues = { FNMUSIC_SOURCE: "musicdl" };');
  // 后端不再临时启动插件进程（保存前启动了也是空闲状态），直接返回「保存后生效」
  enqueue("/app/fnmusic-ext/api/preview", { ok: true, preview: false, deferred: true, note: "保存后生效" });
  await global.handleProviderRadioChange("qqmusic");
  assert.strictEqual(els.get("#toast").textContent, "QQ 音乐：保存后生效");
  assert.strictEqual(els.get("#toast").className, "toast ");
  // 保存栏照常提示未保存
  assert.strictEqual(els.get("#save-note").textContent, "音源切换需保存后生效");
  // 只发一次预览请求，且不去拉 musicdl 的平台列表
  const previews = fetchCalls.filter((c) => c.path.endsWith("/api/preview"));
  assert.strictEqual(previews.length, 1);
  assert.deepStrictEqual(JSON.parse(previews[0].body), { provider: "qqmusic" });
  assert.strictEqual(fetchCalls.filter((c) => c.path.endsWith("/api/platforms")).length, 0);

  // 已启用的音源：后端返回「已启用」时不额外弹提示
  els.get("#toast").textContent = "";
  enqueue("/app/fnmusic-ext/api/preview", { ok: true, preview: false, note: "该音源已启用，进程常驻" });
  assert.strictEqual(await global.startPreview("qqmusic"), true);
  assert.strictEqual(els.get("#toast").textContent, "");
});

/* ------------------------------------------------ 运行 --------------------- */
(async () => {
  let failed = 0;
  for (const [name, fn] of tests) {
    try {
      reset();
      await fn();
      console.log(`ok - ${name}`);
    } catch (exc) {
      failed += 1;
      console.error(`not ok - ${name}\n  ${exc && exc.stack ? exc.stack : exc}`);
    }
  }
  console.log(`${tests.length - failed}/${tests.length} passed, ${failed} failed`);
  process.exitCode = failed ? 1 : 0;
})();
