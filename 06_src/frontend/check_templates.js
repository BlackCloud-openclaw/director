// 前端模板编译自检（node check_templates.js，零依赖）：
// 用 vendor 里的 Vue 编译器逐个编译组件模板与 #app 模板，
// 捕获"模板字符串内转义符被外层 JS 提前解释"这类隐蔽语法错误（曾导致整页挂载失败）。
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const dir = __dirname;
const sandbox = { window: {}, console };
sandbox.window.window = sandbox.window;
// Vue 运行时编译器的 decodeEntities 实现（见 vendor/vue.global.prod.js）：
//   属性路径：p.innerHTML = `<div foo="${esc}">` → p.children[0].getAttribute("foo")
//   文本路径：p.innerHTML = raw → p.textContent
// stub 必须同时模拟这两条路径，否则编译检查会产生假错误。
function decodeBasic(s) {
    return String(s)
        .replace(/&lt;/g, "<").replace(/&gt;/g, ">")
        .replace(/&quot;/g, '"').replace(/&#39;/g, "'")
        .replace(/&nbsp;/g, " ").replace(/&amp;/g, "&");
}
function makeDecoderEl() {
    const el = { _text: "", children: [] };
    Object.defineProperty(el, "innerHTML", {
        get() { return el._text; },
        set(v) {
            v = String(v);
            const m = v.match(/^<div foo="([\s\S]*)">$/);
            if (m) {
                el._text = decodeBasic(m[1]);
                el.children = [{ getAttribute: (name) => (name === "foo" ? el._text : null) }];
            } else {
                el._text = decodeBasic(v);
                el.children = [];
            }
        },
    });
    Object.defineProperty(el, "textContent", {
        get() { return el._text; },
        set(v) { el._text = String(v); },
    });
    return el;
}
sandbox.document = { createElement: makeDecoderEl };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(dir, "vendor/vue.global.prod.js"), "utf8"), sandbox);
// vm 上下文里顶层 var 挂在 context 全局对象上；浏览器构建也可能挂 window
const Vue = sandbox.Vue || sandbox.window.Vue;
if (!Vue || typeof Vue.compile !== "function") {
    console.error("无法加载 Vue 编译器");
    process.exit(1);
}

let failed = 0;
function check(name, tpl) {
    if (!tpl) { console.error("FAIL", name, ": 模板为空"); failed++; return; }
    try {
        Vue.compile(tpl);
        console.log("OK  ", name);
    } catch (e) {
        failed++;
        console.error("FAIL", name, "->", e.message.split("\n")[0]);
    }
}

// 1) 组件模板
for (const f of ["AssetTable.js", "ShotTable.js", "ReviewModal.js"]) {
    vm.runInContext(fs.readFileSync(path.join(dir, "components", f), "utf8"), sandbox);
    const comp = sandbox.window[path.basename(f, ".js")];
    check(f + " template", comp && comp.template);
}

// 2) index.html 的 #app 模板（按 div 配平提取）
const html = fs.readFileSync(path.join(dir, "index.html"), "utf8");
const start = html.indexOf('<div id="app"');
if (start < 0) { console.error("FAIL: index.html 找不到 #app"); process.exit(1); }
let depth = 0, end = -1;
const re = /<div\b|<\/div>/g;
re.lastIndex = start;
let m;
while ((m = re.exec(html))) {
    depth += m[0] === "</div>" ? -1 : 1;
    if (depth === 0) { end = re.lastIndex; break; }
}
check("index.html #app template", html.slice(start, end));

process.exit(failed ? 1 : 0);
