#!/usr/bin/env node
'use strict';
/*
 spigen_capture.js — 장표에 넣을 실물 화면(스크린샷·짧은 영상)을 AI가 직접 찍는다.

 설치 없이 사용자 PC에 있는 Chrome(없으면 Edge)을 파이프(--remote-debugging-pipe)로 조종한다.
 Node 18 이상, macOS·Windows. npm 패키지·ffmpeg 불필요 — 영상은 브라우저 자체 녹화(MediaRecorder)로 만든다.

 명령
   node spigen_capture.js run <scenario.json> [--out <폴더>] [--headless]
   node spigen_capture.js login <url>      찍기 전용 창을 열어 사용자가 직접 로그인 (AI는 비밀번호를 만지지 않는다)
   node spigen_capture.js login-done       로그인 창을 정상 종료해 로그인 상태를 저장
   node spigen_capture.js forget-login     저장된 로그인(찍기 전용 프로필)을 휴지통으로
   node spigen_capture.js check            브라우저·프로필 상태 확인

 종료 코드: 0 완료 / 2 안전 정지(승인 안 된 동작·확인 실패) / 1 오류. 결과는 <out>/result.json.
 시나리오 형식은 SKILL.md "Step 2.5"에 있다.
*/
const { spawn, spawnSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const PROFILE = path.join(os.homedir(), '.spigen-slides', 'capture-profile');
const LOGIN_PID = path.join(os.homedir(), '.spigen-slides', 'login.pid');
const ACCENT = '#FF6B1A';
// 메뉴를 열거나 데이터를 바꾸는 요소 — 시나리오에서 allow로 승인된 클릭만 누른다
const RISKY = /삭제|보관|옵션|저장|전송|발송|보내기|제출|등록|결제|delete|remove|archive|option|save|send|submit|pay/i;

class Stop extends Error {}
const sleep = ms => new Promise(r => setTimeout(r, ms));

// ── 브라우저 ────────────────────────────────────────────────────
function findBrowser() {
  const c = [];
  if (process.platform === 'darwin') {
    c.push('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
           path.join(os.homedir(), 'Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
           '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge');
  } else if (process.platform === 'win32') {
    const pf = process.env['PROGRAMFILES'] || 'C:\\Program Files';
    const pf86 = process.env['PROGRAMFILES(X86)'] || 'C:\\Program Files (x86)';
    const local = process.env['LOCALAPPDATA'] || '';
    c.push(path.join(pf, 'Google\\Chrome\\Application\\chrome.exe'),
           path.join(pf86, 'Google\\Chrome\\Application\\chrome.exe'),
           path.join(local, 'Google\\Chrome\\Application\\chrome.exe'),
           path.join(pf86, 'Microsoft\\Edge\\Application\\msedge.exe'),
           path.join(pf, 'Microsoft\\Edge\\Application\\msedge.exe'));
  } else {
    c.push('/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/microsoft-edge');
  }
  const hit = c.find(p => p && fs.existsSync(p));
  if (!hit) throw new Error('Chrome·Edge를 찾지 못했습니다. 찾아본 위치: ' + c.filter(Boolean).join(', '));
  return hit;
}

function pidAlive(pid) {
  try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; }
}
function loginWindowOpen() {
  if (!fs.existsSync(LOGIN_PID)) return false;
  const pid = Number(fs.readFileSync(LOGIN_PID, 'utf8'));
  return pid && pidAlive(pid) ? pid : false;
}

class CDP {
  constructor(proc) {
    this.out = proc.stdio[3]; this.inp = proc.stdio[4];
    this.id = 0; this.pending = new Map(); this.handlers = []; this.chunks = [];
    this.inp.on('data', d => this._onData(d));
    proc.on('exit', () => { for (const { rej } of this.pending.values()) rej(new Error('브라우저가 종료됨')); this.pending.clear(); });
  }
  _onData(d) {
    let start = 0;
    for (let i = 0; i < d.length; i++) {
      if (d[i] !== 0) continue;
      this.chunks.push(d.subarray(start, i)); start = i + 1;
      const msg = JSON.parse(Buffer.concat(this.chunks).toString('utf8')); this.chunks = [];
      if (msg.id && this.pending.has(msg.id)) {
        const { res, rej } = this.pending.get(msg.id); this.pending.delete(msg.id);
        msg.error ? rej(new Error(msg.error.message)) : res(msg.result);
      } else this.handlers.slice().forEach(h => h(msg));
    }
    if (start < d.length) this.chunks.push(d.subarray(start));
  }
  send(method, params = {}, sessionId, timeout = 60000) {
    const id = ++this.id;
    const msg = { id, method, params }; if (sessionId) msg.sessionId = sessionId;
    this.out.write(JSON.stringify(msg) + '\0');
    return new Promise((res, rej) => {
      const t = setTimeout(() => { this.pending.delete(id); rej(new Error(method + ' 응답 없음')); }, timeout);
      this.pending.set(id, { res: v => { clearTimeout(t); res(v); }, rej: e => { clearTimeout(t); rej(e); } });
    });
  }
  on(method, sessionId, fn) {
    const h = m => { if (m.method === method && m.sessionId === sessionId) fn(m.params); };
    this.handlers.push(h); return () => { const i = this.handlers.indexOf(h); if (i >= 0) this.handlers.splice(i, 1); };
  }
  once(method, sessionId, timeout = 30000) {
    return new Promise((res, rej) => {
      const t = setTimeout(() => { off(); rej(new Error(method + ' 기다리다 시간 초과')); }, timeout);
      const off = this.on(method, sessionId, p => { clearTimeout(t); off(); res(p); });
    });
  }
}

async function openPage(cdp, vw, vh, { background = false, newWindow = false } = {}) {
  const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank', background, newWindow });
  const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
  await cdp.send('Page.enable', {}, sessionId);
  await cdp.send('Runtime.enable', {}, sessionId);
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: vw, height: vh, deviceScaleFactor: 2, mobile: false }, sessionId);
  return { targetId, s: sessionId };
}

// ── 시나리오 실행기 ─────────────────────────────────────────────
// 탭(창) 여러 개와, 탭 안의 액자(iframe — 다른 주소의 화면을 끼워 넣은 것: 앱스크립트 웹앱·사이드바·팝업 등)까지 다룬다.
// 액자 안 요소는 그 액자 안에서 찾고, 누를 때는 화면 기준 위치(액자 자리 + 액자 안 위치)를 쓴다.

// 페이지(또는 액자) 안에서 쓰는 도구 모음 — 찾기·위험 이름 검사·표시·숨김·누름 대상 확인
const HELPER = `window.__cap = {
  RISKY: ${RISKY},
  CTRL: 'button,a[href],input,select,textarea,[role=button],[role=tab],[role=menuitem],[role=option],[role=link],[role=checkbox],[role=switch],[aria-haspopup]',
  // 사람이 볼 수 있는가 — 2px 이상 크기, 숨김·투명(조상까지)을 본다
  vis(e) {
    const r = e.getBoundingClientRect(); if (r.width < 2 || r.height < 2) return false;
    if (e.checkVisibility) return e.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true, opacityProperty: true, visibilityProperty: true });
    const st = getComputedStyle(e); return st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
  },
  // 글자가 눈에 보이는가 — 글자색이 투명하면(코드 편집기의 숨은 입력칸 등) 화면에 없는 글자다
  ink(e) { const m = getComputedStyle(e).color.match(/rgba?\\(([^)]+)\\)/); if (!m) return true; const p = m[1].split(/[ ,\\/]+/).filter(Boolean); return p.length < 4 || parseFloat(p[3]) > 0; },
  // 맥에서 만든 한글 이름은 자모가 분해된 형태(NFD)로 들어 있을 수 있어 한 형태(NFC)로 맞춰 비교한다
  txt(e) { return ((/^(INPUT|TEXTAREA|SELECT)$/.test(e.tagName) ? e.value : e.innerText) || '').normalize('NFC').replace(/\\s+/g, ' ').trim(); },
  find(t) {
    if (typeof t === 'string') return [...document.querySelectorAll(t)].find(e => this.vis(e)) || null;
    if (t && t.text) {
      // 화면에 보이는 모든 요소에서 찾는다 — 글자 내용으로 먼저 가볍게 거른 뒤 보이는지 확인
      const want = t.text.normalize('NFC').replace(/\\s+/g, ' ').trim(), tight = want.replace(/ /g, ''), txt = e => this.txt(e);
      const raw = e => (/^(INPUT|TEXTAREA|SELECT)$/.test(e.tagName) ? (e.value || '') : (e.textContent || '')).normalize('NFC');
      // within: 이 영역(선택자) 안에서만 찾는다 — 예: 툴바의 함수 선택 칸에 무엇이 떠 있는지
      const roots = t.within ? [...document.querySelectorAll(t.within)].filter(e => this.vis(e)) : [document.body];
      const has = roots.flatMap(r => [r, ...r.querySelectorAll('*')])
        .filter(e => !/^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/.test(e.tagName) && raw(e).replace(/\\s+/g, '').includes(tight));
      // 그 글자를 직접 품은 가장 안쪽 요소만 본다 — 바깥 요소는 안쪽 글자를 물려받을 뿐이라,
      // 안쪽이 안 보이면(투명·숨은 입력칸·접힌 말풍선) 그 글자는 화면에 없는 것이다
      const set = new Set(has);
      const all = has.filter(e => ![...e.children].some(c => set.has(c))).filter(e => this.vis(e) && this.ink(e));
      return all.find(e => e.matches(this.CTRL) && txt(e) === want) || all.find(e => txt(e) === want)
        || all.filter(e => txt(e).includes(want)).sort((a, b) => txt(a).length - txt(b).length)[0] || null;
    }
    return null;
  },
  risky(e) {
    const words = []; let n = e;
    for (let i = 0; n && i < 6; i++, n = n.parentElement) {
      const a = (n.getAttribute && (n.getAttribute('aria-label') || n.getAttribute('title') || '')) || '';
      if (this.RISKY.test(a)) words.push(a.slice(0, 40));
      if (i === 0 && this.RISKY.test((n.innerText || '').trim().slice(0, 30))) words.push((n.innerText || '').trim().slice(0, 30));
    }
    return words;
  },
  attrHas(e, want) {
    for (let n = e, i = 0; n && i < 6; i++, n = n.parentElement)
      if (((n.getAttribute && (n.getAttribute('aria-label') || n.getAttribute('title'))) || '').includes(want)) return true;
    return false;
  },
  leaf(want) { want = want.normalize('NFC'); return [...document.querySelectorAll('body *')].filter(e => e.children.length === 0 && this.vis(e) && this.ink(e) && (e.textContent || '').normalize('NFC').includes(want)).length; },
  rect(e) { const r = e.getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width, h: r.height }; },
  // 마우스를 올린 자리에서 처음 걸리는 누를 수 있는 것이 대상 자신인가
  own(x, y) {
    const t = window.__cap_target, h = document.elementFromPoint(x, y); if (!h || !t) return { own: false, by: '없음' };
    const first = h.closest(this.CTRL);
    const own = !!first && (first === t || (t.contains(first) && !t.matches(this.CTRL)) || first.contains(t));
    const d = first || h;
    return { own, by: (d.getAttribute('aria-label') || d.innerText || d.tagName || '').trim().slice(0, 30) };
  },
  select(e) {
    if (e.select) { e.select(); return; }
    if (e.isContentEditable) { const r = document.createRange(); r.selectNodeContents(e); const s = getSelection(); s.removeAllRanges(); s.addRange(r); }
  },
  mark(r) {
    let b = document.getElementById('__cap_mark');
    if (!b) { b = document.createElement('div'); b.id = '__cap_mark';
      b.style.cssText = 'position:fixed;border:3px solid ${ACCENT};border-radius:6px;pointer-events:none;z-index:2147483647;transition:all .3s ease';
      document.body.appendChild(b); }
    Object.assign(b.style, { display: 'block', left: (r.x - 5) + 'px', top: (r.y - 5) + 'px', width: (r.w + 4) + 'px', height: (r.h + 4) + 'px' });
  },
  unmark() { const b = document.getElementById('__cap_mark'); if (b) b.style.display = 'none'; },
  hide(list) {
    let st = document.getElementById('__cap_hide');
    if (!st) { st = document.createElement('style'); st.id = '__cap_hide'; document.head.appendChild(st); }
    const css = [];
    for (const h of list) {
      if (typeof h === 'string') { css.push(h + '{visibility:hidden!important}'); continue; }
      const e = this.find(h.fixedOf || h);
      let n = e; if (h.fixedOf) while (n && n !== document.body && !/fixed|sticky/.test(getComputedStyle(n).position)) n = n.parentElement;
      if (n && n !== document.body) n.style.setProperty('visibility', 'hidden', 'important');
    }
    st.textContent = css.join('\\n');
  }
}`;

// 단축키 이름 → 키 정보. "Mod"는 맥에서 Cmd, 윈도우에서 Ctrl
const NAMED_KEYS = { Enter: [13, '\r'], Tab: [9], Escape: [27], Backspace: [8], Delete: [46], Space: [32, ' '],
  ArrowDown: [40], ArrowUp: [38], ArrowLeft: [37], ArrowRight: [39], Home: [36], End: [35], PageDown: [34], PageUp: [33] };
const PUNCT = { '/': ['Slash', 191], '.': ['Period', 190], ',': ['Comma', 188], ';': ['Semicolon', 186], '-': ['Minus', 189], '=': ['Equal', 187] };
function parseKey(spec) {
  const parts = String(spec).split('+'); const main = parts.pop(); let mods = 0;
  for (const m of parts) {
    const k = m.toLowerCase();
    if (k === 'mod') mods |= process.platform === 'darwin' ? 4 : 2;
    else if (k === 'ctrl' || k === 'control') mods |= 2;
    else if (k === 'cmd' || k === 'meta') mods |= 4;
    else if (k === 'shift') mods |= 8;
    else if (k === 'alt' || k === 'option') mods |= 1;
  }
  let key = main, code = main, vk = 0, text;
  if (NAMED_KEYS[main]) { [vk, text] = NAMED_KEYS[main]; if (main === 'Space') key = ' '; }
  else if (/^[a-z]$/i.test(main)) { key = main.toLowerCase(); code = 'Key' + main.toUpperCase(); vk = main.toUpperCase().charCodeAt(0); text = key; }
  else if (/^[0-9]$/.test(main)) { code = 'Digit' + main; vk = main.charCodeAt(0); text = main; }
  else if (PUNCT[main]) { [code, vk] = PUNCT[main]; text = main; }
  if (mods & 6) text = undefined;              // Ctrl·Cmd 조합은 글자를 넣지 않는다
  if (mods & 8 && text && /^[a-z]$/.test(text)) { key = text = text.toUpperCase(); }
  const commands = [];                          // 맥 입력칸 편집 단축키는 브라우저 명령으로 같이 보낸다
  if (process.platform === 'darwin' && mods & 4) {
    const c = { a: 'selectAll', c: 'copy', v: 'paste', x: 'cut', z: 'undo' }[key.toLowerCase()];
    if (c) commands.push(c);
  }
  return { key, code, vk, text, mods, commands };
}

class Tab {
  constructor(name, page) { this.name = name; this.targetId = page.targetId; this.s = page.s; this.kids = []; this.injected = false; }
}

class Runner {
  constructor(cdp, page, scenario, outDir) {
    Object.assign(this, { cdp, sc: scenario, outDir });
    [this.vw, this.vh] = scenario.viewport || [1440, 900];
    this.files = []; this.log = []; this.rec = null; this.tabs = {}; this.cur = null;
    cdp.handlers.push(m => this.onTarget(m));
    this.first = page;
  }
  async start() { await this.addTab('main', this.first); }
  get s() { return this.cur.s; }
  note(m) { this.log.push(m); console.log('·', m); }

  // ── 탭과 액자 ──
  async addTab(name, page) {
    const t = new Tab(name, page); this.tabs[name] = t; this.cur = t;
    await this.cdp.send('DOM.enable', {}, t.s).catch(() => {});
    await this.cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true }, t.s).catch(() => {});
    await this.cdp.send('Target.setAutoAttach', { autoAttach: true, waitForDebuggerOnStart: false, flatten: true }, t.s);
    return t;
  }
  onTarget(m) {
    if (m.method === 'Target.attachedToTarget' && m.params.targetInfo.type === 'iframe') {
      const tab = Object.values(this.tabs).find(t => t.s === m.sessionId || t.kids.some(k => k.s === m.sessionId));
      if (!tab) return;
      const k = { s: m.params.sessionId, parentS: m.sessionId, frameId: m.params.targetInfo.targetId };
      tab.kids.push(k);
      (async () => {
        for (const d of ['Page.enable', 'Runtime.enable', 'DOM.enable']) await this.cdp.send(d, {}, k.s).catch(() => {});
        await this.cdp.send('Target.setAutoAttach', { autoAttach: true, waitForDebuggerOnStart: false, flatten: true }, k.s).catch(() => {});
      })();
    }
    if (m.method === 'Target.detachedFromTarget')
      for (const t of Object.values(this.tabs)) t.kids = t.kids.filter(k => k.s !== m.params.sessionId);
  }
  // 지금 탭의 모든 화면 조각: 바깥 페이지 → 같은 주소 액자 → 다른 주소 액자(와 그 안의 액자) 순서
  async frames(tab = this.cur) {
    const list = [{ s: tab.s, ctx: undefined, frameId: null, root: true }];
    const world = async (s, frameId) => (await this.cdp.send('Page.createIsolatedWorld', { frameId, worldName: '__cap', grantUniveralAccess: true }, s)).executionContextId;
    const walk = async (s, node) => {
      for (const c of node.childFrames || []) {
        try { list.push({ s, ctx: await world(s, c.frame.id), frameId: c.frame.id, root: false }); } catch (_) {}
        await walk(s, c);
      }
    };
    try { await walk(tab.s, (await this.cdp.send('Page.getFrameTree', {}, tab.s)).frameTree); } catch (_) {}
    for (const k of tab.kids.slice()) {
      try {
        const tr = (await this.cdp.send('Page.getFrameTree', {}, k.s)).frameTree;
        list.push({ s: k.s, ctx: await world(k.s, tr.frame.id), frameId: tr.frame.id, root: true });
        await walk(k.s, tr);
      } catch (_) {}
    }
    return list;
  }
  async evalIn(f, expr) {
    const p = { expression: expr, awaitPromise: true, returnByValue: true }; if (f.ctx) p.contextId = f.ctx;
    const r = await this.cdp.send('Runtime.evaluate', p, f.s);
    if (r.exceptionDetails) throw new Error('페이지 스크립트 오류: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  }
  async ready(f) {
    if (!f.ctx) return this.ensure();
    await this.evalIn(f, `(window.__cap || (${HELPER})) && true`);
  }
  // 액자의 왼쪽 위가 화면(바깥 페이지)에서 어디인가
  async sessOffset(s, tab) {
    if (s === tab.s) return { x: 0, y: 0 };
    const k = tab.kids.find(k => k.s === s); if (!k) return { x: 0, y: 0 };
    const p = await this.sessOffset(k.parentS, tab);
    const own = await this.cdp.send('DOM.getFrameOwner', { frameId: k.frameId }, k.parentS);
    const bm = await this.cdp.send('DOM.getBoxModel', { backendNodeId: own.backendNodeId }, k.parentS);
    return { x: p.x + bm.model.content[0], y: p.y + bm.model.content[1] };
  }
  async offsetOf(f, tab = this.cur) {
    const base = await this.sessOffset(f.s, tab);
    if (f.root) return base;
    const own = await this.cdp.send('DOM.getFrameOwner', { frameId: f.frameId }, f.s);
    const bm = await this.cdp.send('DOM.getBoxModel', { backendNodeId: own.backendNodeId }, f.s);
    return { x: base.x + bm.model.content[0], y: base.y + bm.model.content[1] };
  }
  // 요소를 모든 화면 조각에서 찾아, 그 조각 안에 __cap_target으로 잡아 두고 화면 기준 위치를 돌려준다
  async locate(t) {
    for (const f of await this.frames()) {
      try {
        await this.ready(f);
        const local = await this.evalIn(f, `(() => { const e = __cap.find(${JSON.stringify(t)}); if (!e) return null; window.__cap_target = e; return __cap.rect(e); })()`);
        if (!local) continue;
        const o = await this.offsetOf(f);
        return { f, local, rect: { x: local.x + o.x, y: local.y + o.y, w: local.w, h: local.h } };
      } catch (_) { /* 바뀌는 중인 액자는 건너뛴다 */ }
    }
    return null;
  }
  async remeasure(h) {
    h.local = await this.evalIn(h.f, `__cap.rect(__cap_target)`);
    const o = await this.offsetOf(h.f);
    h.rect = { x: h.local.x + o.x, y: h.local.y + o.y, w: h.local.w, h: h.local.h };
    return h;
  }

  // ── 바깥 페이지 도구 ──
  async js(expr) {
    const r = await this.cdp.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, this.s);
    if (r.exceptionDetails) throw new Error('페이지 스크립트 오류: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  }
  mouse(type, x, y) {
    return this.cdp.send('Input.dispatchMouseEvent', { type, x, y, button: type === 'mouseMoved' ? 'none' : 'left', clickCount: 1 }, this.s);
  }
  async inject() {
    const src = HELPER + '; true';
    if (!this.cur.injected) { await this.cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: src }, this.s); this.cur.injected = true; }
    await this.js(src);
  }
  async ensure() { if (!(await this.js(`!!window.__cap`))) await this.inject(); }
  async hide() { if (this.sc.hide && this.sc.hide.length) await this.js(`window.__cap && __cap.hide(${JSON.stringify(this.sc.hide)})`); }

  async step(st, i) {
    const label = `[${i + 1}] ` + Object.keys(st).join('+');
    if (st.tab && this.cur.name !== st.tab) {
      if (!this.tabs[st.tab]) {
        // 새 창으로 연다 — 녹화 중인 창은 가려져도 계속 찍힌다
        await this.addTab(st.tab, await openPage(this.cdp, this.vw, this.vh, { newWindow: true }));
        this.note(`${label} 새 창 "${st.tab}"`);
      } else {
        this.cur = this.tabs[st.tab];
        await this.cdp.send('Target.activateTarget', { targetId: this.cur.targetId }).catch(() => {});
        this.note(`${label} 창 전환 "${st.tab}"`);
      }
    }
    if (Object.keys(st).length === 1 && st.tab) return;
    if (st.go) {
      const loaded = this.cdp.once('Page.loadEventFired', this.s, 45000);
      await this.cdp.send('Page.navigate', { url: st.go }, this.s);
      await loaded; await sleep(st.wait ?? 1500);
      await this.inject(); await this.hide();
      this.note(`${label} 이동: ${st.go}`); return;
    }
    if (st.wait !== undefined && Object.keys(st).filter(k => k !== 'tab').length === 1) { await sleep(st.wait); return; }
    await this.ensure();
    if (st.waitFor || st.waitGone) {
      // 목록을 주면 그중 하나라도(waitFor) 나타나면 / 모두(waitGone) 사라지면 통과
      const want = st.waitFor || st.waitGone, list = Array.isArray(want) ? want : [want], t0 = Date.now(), lim = st.timeout || 15000;
      while (Date.now() - t0 < lim) {
        let hit = null; for (const w of list) if (await this.locate(w)) { hit = w; break; }
        if (!!hit === !!st.waitFor) { this.note(`${label} ${st.waitFor ? '나타남' : '사라짐'} 확인${hit && list.length > 1 ? ' — ' + JSON.stringify(hit) : ''} (${((Date.now() - t0) / 1000).toFixed(1)}초)`); return; }
        await sleep(400);
      }
      throw new Stop(`${label} ${st.waitFor ? '기다린 요소가 나타나지 않음' : '사라지길 기다린 요소가 그대로 있음'}: ${JSON.stringify(want)}`);
    }
    if (st.hide) { this.sc.hide = (this.sc.hide || []).concat(st.hide); await this.hide(); return; }
    if (st.click) return this.click(st, label);
    if (st.type) return this.type(st, label);
    if (st.key) {
      const k = parseKey(st.key);
      for (const type of ['keyDown', 'keyUp']) {
        const p = { type, key: k.key, code: k.code, windowsVirtualKeyCode: k.vk, modifiers: k.mods };
        if (type === 'keyDown' && k.text) p.text = k.text;
        if (type === 'keyDown' && k.commands.length) p.commands = k.commands;
        await this.cdp.send('Input.dispatchKeyEvent', p, this.s);
      }
      this.note(`${label} 키: ${st.key}`); await sleep(st.wait ?? 600); return;
    }
    if (st.mark) {
      const h = await this.locate(st.mark);
      if (!h) throw new Stop(`${label} 표시할 요소를 찾지 못함`);
      await this.js(`__cap.mark(${JSON.stringify(h.rect)})`); return;
    }
    if (st.unmark) { await this.js(`__cap.unmark()`); return; }
    if (st.shot) return this.shot(st, label);
    if (st.record === 'start') return this.recStart(st, label);
    if (st.record === 'stop') return this.recStop(st, label);
    throw new Error(`${label} 알 수 없는 단계`);
  }

  // 마우스로 누르기 — 마우스를 올린 뒤 처음 걸리는 누를 수 있는 것이 대상 자신일 때만 실제로 누르고, 아니면 요소를 직접 누른다
  async press(h, label) {
    const x = h.rect.x + h.rect.w / 2, y = h.rect.y + h.rect.h / 2;
    await this.mouse('mouseMoved', x, y); await sleep(600);
    await this.remeasure(h);
    const lx = h.local.x + h.local.w / 2, ly = h.local.y + h.local.h / 2;
    let hit = await this.evalIn(h.f, `__cap.own(${lx}, ${ly})`);
    // 액자 안 요소인데 바깥 페이지의 다른 것(팝업 등)이 그 자리를 덮고 있으면 직접 누른다
    if (hit.own && h.f.ctx) {
      const outer = await this.js(`(() => { const e = document.elementFromPoint(${x}, ${y}); return e ? e.tagName : ''; })()`);
      if (hit.own && !/^(IFRAME|FRAME)$/.test(outer)) hit = { own: false, by: '바깥 ' + outer };
    }
    const px = h.rect.x + h.rect.w / 2, py = h.rect.y + h.rect.h / 2;
    if (hit.own) { await this.mouse('mousePressed', px, py); await this.mouse('mouseReleased', px, py); }
    else await this.evalIn(h.f, `__cap_target.click(), true`);
    return hit;
  }

  async click(st, label) {
    const c = st.click;
    if (typeof c === 'object' && c.x !== undefined) {
      // 화면에 그림으로 그려진 UI: 좌표로 누르되, 마우스를 올려 앱이 보여 주는 글자(툴팁 등)가 expect와 맞을 때만
      if (!c.expect) throw new Stop(`${label} 좌표 클릭에는 확인할 글자(expect)가 필요함`);
      await this.mouse('mouseMoved', c.x, c.y); await sleep(800);
      let seen = false, risky = [];
      for (const f of await this.frames()) {
        try {
          await this.ready(f);
          const o = await this.offsetOf(f);
          const r = await this.evalIn(f, `(() => {
            const want = ${JSON.stringify(c.expect)}, x = ${c.x - o.x}, y = ${c.y - o.y};
            const inside = x >= 0 && y >= 0 && x <= innerWidth && y <= innerHeight;
            const at = inside ? document.elementFromPoint(x, y) : null;
            return { leaf: __cap.leaf(want) > 0, attr: !!at && __cap.attrHas(at, want), frame: !!at && /^(IFRAME|FRAME)$/.test(at.tagName), risky: at ? __cap.risky(at) : [] };
          })()`);
          if (r.leaf || r.attr) seen = true;
          if (!r.frame && r.risky.length) risky = r.risky;
        } catch (_) {}
      }
      if (!seen) throw new Stop(`${label} (${c.x},${c.y})에서 "${c.expect}"를 확인하지 못해 누르지 않음`);
      if (risky.length && !st.allow) throw new Stop(`${label} 승인 안 된 위험 요소: ${risky.join(' / ')}`);
      if (this.recHere() || st.mark) await this.js(`__cap.mark({ x: ${c.x - 14}, y: ${c.y - 14}, w: 28, h: 28 })`), await sleep(350);
      await this.mouse('mousePressed', c.x, c.y); await this.mouse('mouseReleased', c.x, c.y);
      await this.mouse('mouseMoved', 5, 5);
      this.note(`${label} 좌표 클릭 (${c.x},${c.y}) — "${c.expect}" 확인 후`); await sleep(st.wait ?? 1200); return;
    }
    // 요소를 직접 집어 누른다 (액자 안이어도)
    const h = await this.locate(c);
    if (!h) throw new Stop(`${label} 누를 요소를 찾지 못함: ${JSON.stringify(c)}`);
    await this.evalIn(h.f, `__cap_target.scrollIntoView({ block: 'center', inline: 'center' }), true`);
    await sleep(250); await this.remeasure(h);
    const risky = await this.evalIn(h.f, `__cap.risky(__cap_target)`);
    if (risky.length && !st.allow) throw new Stop(`${label} 승인 안 된 위험 요소: ${risky.join(' / ')}`);
    if (this.recHere() || st.mark) { await this.js(`__cap.mark(${JSON.stringify(h.rect)})`); await sleep(400); }
    const hit = await this.press(h, label);
    await this.mouse('mouseMoved', 5, 5);
    const where = h.f.ctx ? ' (액자 안)' : '';
    this.note(`${label} 클릭: ${JSON.stringify(c)}${where}${hit.own ? '' : ` (포인터 아래 "${hit.by}"이(가) 먼저 걸려 → 요소 직접 클릭)`}`);
    await sleep(st.wait ?? 1200);
  }

  // 입력 — 기본은 칸에 있던 글자를 바꿔 쓴다("append": true면 이어 쓰기)
  async type(st, label) {
    const h = await this.locate(st.type);
    if (!h) throw new Stop(`${label} 입력칸을 찾지 못함: ${JSON.stringify(st.type)}`);
    await this.evalIn(h.f, `__cap_target.scrollIntoView({ block: 'center' }), true`);
    await sleep(200); await this.remeasure(h);
    if (h.f.ctx) await this.press(h, label);                 // 액자 안 칸은 눌러서 커서를 옮긴다
    else await this.evalIn(h.f, `__cap_target.focus(), true`);
    if (!st.append) await this.evalIn(h.f, `__cap.select(__cap_target), true`);
    if (this.recHere() || st.mark) await this.js(`__cap.mark(${JSON.stringify(h.rect)})`);
    const text = String(st.value ?? '');
    if (this.recHere()) for (const ch of text) { await this.cdp.send('Input.insertText', { text: ch }, this.s); await sleep(90); }
    else await this.cdp.send('Input.insertText', { text }, this.s);
    this.note(`${label} 입력: ${text}${h.f.ctx ? ' (액자 안)' : ''}`); await sleep(st.wait ?? 300);
  }

  async clipRect(spec) {
    if (!spec) return null;
    const one = async t => {
      if (t && t.x !== undefined && t.w !== undefined) return t;
      const h = await this.locate(t); return h ? h.rect : null;
    };
    let r;
    if (spec.union) {
      const rs = []; for (const t of spec.union) rs.push(await one(t));
      if (rs.some(v => !v)) return null;
      const x1 = Math.min(...rs.map(v => v.x)), y1 = Math.min(...rs.map(v => v.y));
      r = { x: x1, y: y1, w: Math.max(...rs.map(v => v.x + v.w)) - x1, h: Math.max(...rs.map(v => v.y + v.h)) - y1 };
    } else r = await one(spec.target || spec);
    if (!r) return null;
    const p = spec.pad === undefined ? 0 : spec.pad, [pt, pr, pb, pl] = Array.isArray(p) ? p : [p, p, p, p];
    r = { x: r.x - pl, y: r.y - pt, w: r.w + pl + pr, h: r.h + pt + pb };
    if (spec.x !== undefined) r.x = spec.x;
    if (spec.w !== undefined) r.w = spec.w;
    const x = Math.max(0, r.x), y = Math.max(0, r.y);
    return { x, y, w: Math.min(this.vw, r.x + r.w) - x, h: Math.min(this.vh, r.y + r.h) - y };
  }

  async shot(st, label) {
    await this.hide();
    if (st.unmark !== false && !st.keepMark) await this.js(`__cap.unmark()`);
    const clip = await this.clipRect(st.clip);
    if (st.clip && !clip) throw new Stop(`${label} 찍을 영역을 찾지 못함: ${JSON.stringify(st.clip)}`);
    const p = { format: 'png' };
    if (clip) {
      const sc = await this.js(`({ x: scrollX, y: scrollY })`);
      p.clip = { x: clip.x + sc.x, y: clip.y + sc.y, width: clip.w, height: clip.h, scale: 1 };
    }
    const { data } = await this.cdp.send('Page.captureScreenshot', p, this.s);
    const file = path.join(this.outDir, st.shot + '.png');
    fs.writeFileSync(file, Buffer.from(data, 'base64'));
    const buf = fs.readFileSync(file);
    const w = buf.readUInt32BE(16), h = buf.readUInt32BE(20);
    this.files.push({ name: st.shot, kind: 'image', file, width: w, height: h });
    this.note(`${label} 찍음: ${file} (${w}×${h})`);
  }

  // 녹화는 시작한 창에 묶인다 — 다른 창으로 옮겨 일해도(예: 편집기에서 실행) 녹화 창의 변화만 담긴다
  // 지금 조작하는 창이 녹화 중인 창인가 — 표시·천천히 입력은 영상에 찍힐 때만 한다
  recHere() { return !!this.rec && this.rec.tab === this.cur; }

  async recStart(st, label) {
    if (this.rec) throw new Error(`${label} 이미 녹화 중`);
    await this.hide();
    const frames = [], tab = this.cur;
    const off = this.cdp.on('Page.screencastFrame', tab.s, p => {
      frames.push({ t: Date.now(), data: p.data });
      this.cdp.send('Page.screencastFrameAck', { sessionId: p.sessionId }, tab.s).catch(() => {});
    });
    await this.cdp.send('Page.startScreencast', { format: 'jpeg', quality: 88, maxWidth: this.vw * 2, maxHeight: this.vh * 2 }, tab.s);
    const clip = await this.clipRect(st.clip);
    if (st.clip && !clip) { await this.cdp.send('Page.stopScreencast', {}, tab.s); off(); throw new Stop(`${label} 녹화 영역을 찾지 못함`); }
    this.rec = { tab, frames, off, clip, name: st.name || 'clip', realtime: !!st.realtime, idleMax: st.idleMax ?? 900 };
    this.note(`${label} 녹화 시작`); await sleep(500);
  }

  async recStop(st, label) {
    if (!this.rec) throw new Error(`${label} 녹화 중이 아님`);
    const rec = this.rec;
    await sleep(st.hold ?? 1200);
    const endT = Date.now();
    await this.cdp.send('Page.stopScreencast', {}, rec.tab.s); rec.off(); this.rec = null;
    await this.cdp.send('Runtime.evaluate', { expression: 'window.__cap && __cap.unmark()' }, rec.tab.s).catch(() => {});
    const name = st.name || rec.name;
    if (rec.frames.length < 2) throw new Error(`${label} 녹화된 화면이 없음(창이 최소화돼 있었을 수 있음)`);
    const v = await encode(this.cdp, rec.frames, rec.clip, this.vw, { endT, realtime: rec.realtime, idleMax: rec.idleMax, holdMax: st.hold ?? 1200 });
    await this.cdp.send('Target.activateTarget', { targetId: this.cur.targetId }).catch(() => {});
    const file = path.join(this.outDir, name + '.' + (v.mime.includes('mp4') ? 'mp4' : 'webm'));
    fs.writeFileSync(file, Buffer.from(v.b64, 'base64'));
    this.files.push({ name, kind: 'video', file, width: v.w, height: v.h, durationMs: v.ms, realMs: v.realMs, mime: v.mime });
    const squeezed = v.realMs - v.ms > 1500 ? ` / 실제 ${(v.realMs / 1000).toFixed(1)}초 — 화면이 안 바뀐 구간을 줄임` : '';
    this.note(`${label} 영상: ${file} (${v.w}×${v.h}, ${(v.ms / 1000).toFixed(1)}초${squeezed})`);
  }
}

// 받아 둔 화면 프레임을 같은 브라우저 안의 canvas + MediaRecorder로 영상 파일로 만든다(ffmpeg 불필요).
// 화면이 바뀌지 않은 채 오래 머문 구간(스크립트가 도는 동안 등)은 idleMax(기본 0.9초)로 줄인다.
// 마지막 장면은 holdMax만큼 보여 준다. realtime이면 줄이지 않는다.
async function encode(cdp, frames, clip, vw, { endT, realtime = false, idleMax = 900, holdMax = 1200 } = {}) {
  const pg = await openPage(cdp, 800, 600);
  await cdp.send('Target.activateTarget', { targetId: pg.targetId }).catch(() => {});
  const t0 = frames[0].t;
  const list = frames.map(f => ({ t: f.t - t0, d: f.data }));
  const end = Math.max((endT || frames[frames.length - 1].t + 300) - t0, list[list.length - 1].t + 100);
  const ev = async (expr, timeout = 120000) => {
    const r = await cdp.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, pg.s, timeout);
    if (r.exceptionDetails) throw new Error('영상 만들기 실패: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  };
  await ev(`window.__f = ${JSON.stringify(list)}; true`);
  // 1) 프레임을 풀고, 장면이 바뀌었는지(작게 줄여 비교) 판단해 시간표를 다시 짠다
  const plan = await ev(`(async () => {
    window.__imgs = await Promise.all(__f.map(f => new Promise(r => { const i = new Image(); i.onload = () => r(i); i.src = 'data:image/jpeg;base64,' + f.d; })));
    const im = __imgs, k = im[0].naturalWidth / ${vw}, c = ${JSON.stringify(clip)};
    window.__crop = { sx: c ? c.x * k : 0, sy: c ? c.y * k : 0, sw: c ? c.w * k : im[0].naturalWidth, sh: c ? c.h * k : im[0].naturalHeight };
    const W = 240, H = Math.max(2, Math.round(240 * __crop.sh / __crop.sw));
    const sm = document.createElement('canvas'); sm.width = W; sm.height = H; const sg = sm.getContext('2d', { willReadFrequently: true });
    const gray = i => { sg.drawImage(im[i], __crop.sx, __crop.sy, __crop.sw, __crop.sh, 0, 0, W, H); const d = sg.getImageData(0, 0, W, H).data; const g = new Uint8Array(W * H); for (let p = 0; p < g.length; p++) g[p] = (d[p * 4] * 3 + d[p * 4 + 1] * 6 + d[p * 4 + 2]) / 10; return g; };
    const T = __f.map(f => f.t), n = T.length, dur = T.map((t, i) => (i + 1 < n ? T[i + 1] : ${end}) - t);
    let prev = gray(0); const changed = [true];
    for (let i = 1; i < n; i++) { const g = gray(i); let cnt = 0; for (let p = 0; p < g.length; p++) if (Math.abs(g[p] - prev[p]) > 20) cnt++; changed.push(cnt >= 4); prev = g; }
    // 장면 묶음: 바뀐 프레임에서 시작해 다음 바뀐 프레임 전까지
    const nd = dur.slice();
    if (!${realtime}) {
      let a = 0;
      while (a < n) {
        let b = a + 1; while (b < n && !changed[b]) b++;
        let dwell = 0; for (let i = a; i < b; i++) dwell += dur[i];
        const cap = b >= n ? ${holdMax} : ${idleMax};
        if (dwell > cap) for (let i = a; i < b; i++) nd[i] = dur[i] * cap / dwell;
        a = b;
      }
    }
    const NT = [0]; for (let i = 0; i < n - 1; i++) NT.push(NT[i] + nd[i]);
    window.__T = NT;
    return { total: Math.round(NT[n - 1] + nd[n - 1]), real: Math.round(${end}) };
  })()`);
  // 2) 새 시간표대로 그리며 녹화
  const out = await ev(`(async () => {
    const mime = ['video/mp4;codecs=avc1.42E01E', 'video/mp4', 'video/webm;codecs=vp9', 'video/webm'].find(t => MediaRecorder.isTypeSupported(t));
    const { sx, sy, sw, sh } = __crop;
    const cv = document.createElement('canvas'); cv.width = Math.round(sw / 2) * 2; cv.height = Math.round(sh / 2) * 2;
    document.body.appendChild(cv); const g = cv.getContext('2d');
    const rec = new MediaRecorder(cv.captureStream(30), { mimeType: mime, videoBitsPerSecond: 8e6 });
    const parts = []; rec.ondataavailable = e => e.data.size && parts.push(e.data);
    const done = new Promise(r => rec.onstop = r);
    const draw = i => g.drawImage(__imgs[i], sx, sy, sw, sh, 0, 0, cv.width, cv.height);
    draw(0); rec.start(250);
    const start = performance.now();
    await new Promise(res => { const tick = () => {
      const el = performance.now() - start; let i = 0;
      while (i + 1 < __T.length && __T[i + 1] <= el) i++;
      draw(i);
      if (el < ${plan.total}) setTimeout(tick, 16); else res();
    }; tick(); });
    rec.stop(); await done;
    const blob = new Blob(parts, { type: mime });
    const b64 = await new Promise(r => { const fr = new FileReader(); fr.onload = () => r(fr.result.split(',')[1]); fr.readAsDataURL(blob); });
    return { mime, b64, w: cv.width, h: cv.height };
  })()`, plan.total + 120000);
  await cdp.send('Target.closeTarget', { targetId: pg.targetId }).catch(() => {});
  return { ...out, ms: plan.total, realMs: plan.real };
}

function launch(args, { profile, headless, vw, vh }) {
  const dir = profile ? PROFILE : fs.mkdtempSync(path.join(os.tmpdir(), 'spigen-cap-'));
  fs.mkdirSync(dir, { recursive: true });
  const a = ['--remote-debugging-pipe', '--user-data-dir=' + dir, '--no-first-run', '--no-default-browser-check',
    '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding', '--disable-background-timer-throttling',
    '--hide-scrollbars', '--mute-audio', `--window-size=${vw + 40},${vh + 140}`, 'about:blank'];
  if (headless) a.unshift('--headless');
  const proc = spawn(findBrowser(), a, { stdio: ['ignore', 'ignore', 'pipe', 'pipe', 'pipe'] });
  return { proc, dir, temp: !profile };
}

async function run(scenarioPath, outDir, headless) {
  const sc = JSON.parse(fs.readFileSync(scenarioPath, 'utf8'));
  outDir = path.resolve(outDir || path.join(path.dirname(path.resolve(scenarioPath)), 'capture'));
  fs.mkdirSync(outDir, { recursive: true });
  const [vw, vh] = sc.viewport || [1440, 900];
  const result = { ok: false, scenario: path.resolve(scenarioPath), files: [], log: [] };
  if (sc.login && loginWindowOpen()) {
    result.reason = '로그인 창이 아직 열려 있음 — 먼저 `login-done`으로 닫는다';
    fs.writeFileSync(path.join(outDir, 'result.json'), JSON.stringify(result, null, 2));
    console.error('정지:', result.reason); return 2;
  }
  const { proc, dir, temp } = launch([], { profile: !!sc.login, headless, vw, vh });
  const cdp = new CDP(proc);
  let code = 0, runner;
  try {
    const page = await openPage(cdp, vw, vh);
    runner = new Runner(cdp, page, sc, outDir);
    await runner.start();
    for (let i = 0; i < sc.steps.length; i++) await runner.step(sc.steps[i], i);
    result.ok = true;
  } catch (e) {
    code = e instanceof Stop ? 2 : 1;
    result.reason = e.message;
    console.error((code === 2 ? '정지: ' : '오류: ') + e.message);
    if (runner) try {
      const { data } = await cdp.send('Page.captureScreenshot', { format: 'png' }, runner.s, 10000);
      const f = path.join(outDir, '_stopped_at.png'); fs.writeFileSync(f, Buffer.from(data, 'base64'));
      result.stoppedScreen = f;
    } catch (_) {}
    // 녹화 중에 멈췄으면 그때까지 찍힌 화면을 버리지 않고 영상으로 남긴다
    if (runner && runner.rec) try { await runner.recStop({ hold: 600, name: runner.rec.name + '_중단' }, '(멈춤)'); } catch (_) {}
  } finally {
    if (runner) { result.files = runner.files; result.log = runner.log; }
    fs.writeFileSync(path.join(outDir, 'result.json'), JSON.stringify(result, null, 2));
    await cdp.send('Browser.close', {}, undefined, 5000).catch(() => {});
    await sleep(800); try { proc.kill(); } catch (_) {}
    if (temp) setTimeout(() => { try { fs.rmSync(dir, { recursive: true, force: true }); } catch (_) {} }, 600);
  }
  console.log('결과:', path.join(outDir, 'result.json'));
  return code;
}

// ── 로그인 관리 ─────────────────────────────────────────────────
function login(url) {
  if (loginWindowOpen()) { console.log('로그인 창이 이미 열려 있습니다.'); return 0; }
  fs.mkdirSync(PROFILE, { recursive: true });
  // 원격 조종 없이 평범한 창으로 연다 — 사이트가 자동화 브라우저로 보고 로그인을 막지 않게
  const p = spawn(findBrowser(), ['--user-data-dir=' + PROFILE, '--no-first-run', '--no-default-browser-check', url || 'about:blank'],
    { detached: true, stdio: 'ignore' });
  p.unref();
  fs.writeFileSync(LOGIN_PID, String(p.pid));
  console.log('찍기 전용 창을 열었습니다. 사용자가 직접 로그인한 뒤 `login-done`으로 닫습니다.');
  console.log('저장 위치:', PROFILE);
  return 0;
}
async function loginDone() {
  const pid = loginWindowOpen();
  if (!pid) { console.log('열려 있는 로그인 창이 없습니다.'); return 0; }
  if (process.platform === 'win32') spawnSync('taskkill', ['/PID', String(pid), '/T']);
  else process.kill(pid, 'SIGTERM');   // 정상 종료 신호 — 브라우저가 로그인 상태를 디스크에 쓰고 닫힌다
  for (let i = 0; i < 40 && pidAlive(pid); i++) await sleep(250);
  if (pidAlive(pid)) { console.log('창이 아직 닫히지 않았습니다. 창을 직접 종료해 주세요.'); return 1; }
  fs.unlinkSync(LOGIN_PID);
  console.log('로그인 창을 닫았습니다. 로그인 상태가 저장됐습니다.');
  return 0;
}
async function forgetLogin() {
  if (loginWindowOpen()) await loginDone();
  if (!fs.existsSync(PROFILE)) { console.log('저장된 로그인이 없습니다.'); return 0; }
  let ok = false;
  if (process.platform === 'darwin' && fs.existsSync('/usr/bin/trash')) {
    ok = spawnSync('/usr/bin/trash', [PROFILE]).status === 0;
  } else if (process.platform === 'darwin') {
    const r = spawnSync('osascript', ['-e', `tell application "Finder" to delete POSIX file "${PROFILE}"`]);
    ok = r.status === 0;
  } else if (process.platform === 'win32') {
    const ps = `Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('${PROFILE.replace(/'/g, "''")}','OnlyErrorDialogs','SendToRecycleBin')`;
    ok = spawnSync('powershell', ['-NoProfile', '-Command', ps]).status === 0;
  } else {
    ok = spawnSync('gio', ['trash', PROFILE]).status === 0;
  }
  console.log(ok ? '저장된 로그인을 휴지통으로 옮겼습니다: ' + PROFILE : '휴지통으로 옮기지 못했습니다. 이 폴더를 직접 지워 주세요: ' + PROFILE);
  return ok ? 0 : 1;
}
function check() {
  let b = null; try { b = findBrowser(); } catch (e) { console.log('브라우저: 없음 —', e.message); }
  if (b) console.log('브라우저:', b);
  console.log('Node:', process.version, Number(process.versions.node.split('.')[0]) >= 18 ? '(사용 가능)' : '(18 이상 필요)');
  console.log('찍기 전용 로그인:', fs.existsSync(PROFILE) ? '저장돼 있음 — ' + PROFILE : '없음');
  console.log('로그인 창:', loginWindowOpen() ? '열려 있음' : '닫혀 있음');
  return b ? 0 : 1;
}

module.exports = { CDP, openPage, launch, findBrowser, Runner, encode, parseKey, Stop, sleep };

if (require.main === module) (async () => {
  const [cmd, ...rest] = process.argv.slice(2);
  const flag = n => { const i = rest.indexOf(n); return i >= 0 ? rest[i + 1] : undefined; };
  let code;
  if (cmd === 'run' && rest[0]) code = await run(rest[0], flag('--out'), rest.includes('--headless'));
  else if (cmd === 'login') code = login(rest[0]);
  else if (cmd === 'login-done') code = await loginDone();
  else if (cmd === 'forget-login') code = await forgetLogin();
  else if (cmd === 'check') code = check();
  else { console.log('사용: node spigen_capture.js run <scenario.json> [--out 폴더] [--headless] | login <url> | login-done | forget-login | check'); code = 1; }
  process.exit(code);
})().catch(e => { console.error('오류:', e.message); process.exit(1); });
