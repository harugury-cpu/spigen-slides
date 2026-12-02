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

async function openPage(cdp, vw, vh, { background = false } = {}) {
  const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank', background });
  const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
  await cdp.send('Page.enable', {}, sessionId);
  await cdp.send('Runtime.enable', {}, sessionId);
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: vw, height: vh, deviceScaleFactor: 2, mobile: false }, sessionId);
  return { targetId, s: sessionId };
}

// ── 시나리오 실행기 ─────────────────────────────────────────────
class Runner {
  constructor(cdp, page, scenario, outDir) {
    Object.assign(this, { cdp, s: page.s, page, sc: scenario, outDir });
    [this.vw, this.vh] = scenario.viewport || [1440, 900];
    this.files = []; this.log = []; this.rec = null;
  }
  note(m) { this.log.push(m); console.log('·', m); }
  async js(expr) {
    const r = await this.cdp.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, this.s);
    if (r.exceptionDetails) throw new Error('페이지 스크립트 오류: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  }
  mouse(type, x, y) {
    return this.cdp.send('Input.dispatchMouseEvent', { type, x, y, button: type === 'mouseMoved' ? 'none' : 'left', clickCount: 1 }, this.s);
  }
  // 페이지 안에서 쓰는 도구 모음(찾기·위험 이름 검사·표시·숨김)
  async inject() {
    const src = `window.__cap = {
      RISKY: ${RISKY},
      vis(e) { const r = e.getBoundingClientRect(); const st = getComputedStyle(e); return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; },
      find(t) {
        if (typeof t === 'string') return [...document.querySelectorAll(t)].find(e => this.vis(e)) || null;
        if (t && t.text) {
          const want = t.text, all = [...document.querySelectorAll('button,a,[role=button],[role=tab],[role=menuitem],input,label,span,div,li,td,h1,h2,h3,p')].filter(e => this.vis(e));
          const txt = e => (e.innerText || e.value || '').trim();
          return all.find(e => /^(BUTTON|A)$/.test(e.tagName) && txt(e) === want) || all.find(e => txt(e) === want)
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
      rect(e) { const r = e.getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width, h: r.height }; },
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
    }; true`;
    if (!this.injected) { await this.cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: src }, this.s); this.injected = true; }
    await this.js(src);
  }
  async ensure() { if (!(await this.js(`!!window.__cap`))) await this.inject(); }
  async hide() { if (this.sc.hide && this.sc.hide.length) await this.js(`window.__cap && __cap.hide(${JSON.stringify(this.sc.hide)})`); }

  async step(st, i) {
    const label = `[${i + 1}] ` + Object.keys(st).join('+');
    if (st.go) {
      const loaded = this.cdp.once('Page.loadEventFired', this.s, 45000);
      await this.cdp.send('Page.navigate', { url: st.go }, this.s);
      await loaded; await sleep(st.wait ?? 1500);
      await this.inject(); await this.hide();
      this.note(`${label} 이동: ${st.go}`); return;
    }
    if (st.wait !== undefined && Object.keys(st).length === 1) { await sleep(st.wait); return; }
    await this.ensure();
    if (st.waitFor) {
      const t0 = Date.now(), lim = st.timeout || 15000;
      while (Date.now() - t0 < lim) {
        if (await this.js(`!!(window.__cap && __cap.find(${JSON.stringify(st.waitFor)}))`)) { this.note(`${label} 나타남 확인`); return; }
        await sleep(300);
      }
      throw new Stop(`${label} 기다린 요소가 나타나지 않음: ${JSON.stringify(st.waitFor)}`);
    }
    if (st.hide) { this.sc.hide = (this.sc.hide || []).concat(st.hide); await this.hide(); return; }
    if (st.click) return this.click(st, label);
    if (st.type) {
      const r = await this.js(`(() => { const e = __cap.find(${JSON.stringify(st.type)}); if (!e) return null; e.scrollIntoView({ block: 'center' }); e.focus(); return __cap.rect(e); })()`);
      if (!r) throw new Stop(`${label} 입력칸을 찾지 못함: ${JSON.stringify(st.type)}`);
      if (this.rec || st.mark) await this.js(`__cap.mark(${JSON.stringify(r)})`);
      const text = String(st.value ?? '');
      if (this.rec) for (const ch of text) { await this.cdp.send('Input.insertText', { text: ch }, this.s); await sleep(90); }
      else await this.cdp.send('Input.insertText', { text }, this.s);
      this.note(`${label} 입력: ${text}`); await sleep(st.wait ?? 300); return;
    }
    if (st.key) {
      const codes = { Enter: 13, Tab: 9, Escape: 27, ArrowDown: 40, ArrowUp: 38 };
      for (const type of ['keyDown', 'keyUp'])
        await this.cdp.send('Input.dispatchKeyEvent', { type, key: st.key, code: st.key, windowsVirtualKeyCode: codes[st.key] || 0, text: type === 'keyDown' && st.key === 'Enter' ? '\r' : undefined }, this.s);
      this.note(`${label} 키: ${st.key}`); await sleep(st.wait ?? 600); return;
    }
    if (st.mark) {
      const r = await this.js(`(() => { const e = __cap.find(${JSON.stringify(st.mark)}); return e ? __cap.rect(e) : null; })()`);
      if (!r) throw new Stop(`${label} 표시할 요소를 찾지 못함`);
      await this.js(`__cap.mark(${JSON.stringify(r)})`); return;
    }
    if (st.unmark) { await this.js(`__cap.unmark()`); return; }
    if (st.shot) return this.shot(st, label);
    if (st.record === 'start') return this.recStart(st, label);
    if (st.record === 'stop') return this.recStop(st, label);
    throw new Error(`${label} 알 수 없는 단계`);
  }

  async click(st, label) {
    const c = st.click;
    if (typeof c === 'object' && c.x !== undefined) {
      // 화면에 그림으로 그려진 UI: 좌표로 누르되, 마우스를 올려 앱이 보여 주는 글자(툴팁 등)가 expect와 맞을 때만
      if (!c.expect) throw new Stop(`${label} 좌표 클릭에는 확인할 글자(expect)가 필요함`);
      await this.mouse('mouseMoved', c.x, c.y); await sleep(800);
      const seen = await this.js(`(() => {
        const want = ${JSON.stringify(c.expect)};
        const leaf = [...document.querySelectorAll('body *')].filter(e => e.children.length === 0 && __cap.vis(e) && (e.textContent || '').includes(want)).length;
        const at = document.elementFromPoint(${c.x}, ${c.y}); let n = at, attr = false;
        for (let i = 0; n && i < 6; i++, n = n.parentElement) if (((n.getAttribute && (n.getAttribute('aria-label') || n.getAttribute('title'))) || '').includes(want)) attr = true;
        return { ok: leaf > 0 || attr, risky: at ? __cap.risky(at) : [] };
      })()`);
      if (!seen.ok) throw new Stop(`${label} (${c.x},${c.y})에서 "${c.expect}"를 확인하지 못해 누르지 않음`);
      if (seen.risky.length && !st.allow) throw new Stop(`${label} 승인 안 된 위험 요소: ${seen.risky.join(' / ')}`);
      if (this.rec || st.mark) await this.js(`__cap.mark({ x: ${c.x - 14}, y: ${c.y - 14}, w: 28, h: 28 })`), await sleep(350);
      await this.mouse('mousePressed', c.x, c.y); await this.mouse('mouseReleased', c.x, c.y);
      await this.mouse('mouseMoved', 5, 5);
      this.note(`${label} 좌표 클릭 (${c.x},${c.y}) — "${c.expect}" 확인 후`); await sleep(st.wait ?? 1200); return;
    }
    // 요소를 직접 집어 누른다
    const info = await this.js(`(() => {
      const e = __cap.find(${JSON.stringify(c)}); if (!e) return null;
      e.scrollIntoView({ block: 'center', inline: 'center' });
      window.__cap_target = e;
      return { rect: __cap.rect(e), risky: __cap.risky(e), tag: e.tagName };
    })()`);
    if (!info) throw new Stop(`${label} 누를 요소를 찾지 못함: ${JSON.stringify(c)}`);
    await sleep(250); info.rect = await this.js(`__cap.rect(__cap_target)`);
    if (info.risky.length && !st.allow) throw new Stop(`${label} 승인 안 된 위험 요소: ${info.risky.join(' / ')}`);
    if (this.rec || st.mark) { await this.js(`__cap.mark(${JSON.stringify(info.rect)})`); await sleep(400); }
    const x = info.rect.x + info.rect.w / 2, y = info.rect.y + info.rect.h / 2;
    await this.mouse('mouseMoved', x, y); await sleep(600);
    // 마우스를 올려 화면이 자리 잡은 뒤, 포인터 아래에서 처음 만나는 누를 수 있는 것이 대상 자신일 때만 실제로 누른다.
    // 올리면 나타나는 "…" 같은 다른 버튼(대상 안에 있든 위에 떴든)이 먼저 걸리면 대상 요소를 직접 누른다.
    const hit = await this.js(`(() => {
      const CTRL = 'button,a[href],input,select,textarea,[role=button],[role=tab],[role=menuitem],[role=link],[role=checkbox],[role=switch],[aria-haspopup]';
      const h = document.elementFromPoint(${x}, ${y}); if (!h) return { own: false, by: '없음' };
      const first = h.closest(CTRL);
      const own = !!first && (first === __cap_target || (__cap_target.contains(first) && !__cap_target.matches(CTRL)) || first.contains(__cap_target));
      const d = first || h;
      return { own, by: (d.getAttribute('aria-label') || d.innerText || d.tagName || '').trim().slice(0, 30) };
    })()`);
    if (hit.own) { await this.mouse('mousePressed', x, y); await this.mouse('mouseReleased', x, y); }
    else await this.js(`__cap_target.click(), true`);
    await this.mouse('mouseMoved', 5, 5);
    this.note(`${label} 클릭: ${JSON.stringify(c)}${hit.own ? '' : ` (포인터 아래 "${hit.by}"이(가) 먼저 걸려 → 요소 직접 클릭)`}`);
    await sleep(st.wait ?? 1200);
  }

  async clipRect(spec) {
    if (!spec) return null;
    return this.js(`(() => {
      const spec = ${JSON.stringify(spec)};
      const one = t => { if (t && t.x !== undefined && t.w !== undefined) return t; const e = __cap.find(t); return e ? __cap.rect(e) : null; };
      let r;
      if (spec.union) {
        const rs = spec.union.map(one); if (rs.some(v => !v)) return null;
        const x1 = Math.min(...rs.map(v => v.x)), y1 = Math.min(...rs.map(v => v.y));
        r = { x: x1, y: y1, w: Math.max(...rs.map(v => v.x + v.w)) - x1, h: Math.max(...rs.map(v => v.y + v.h)) - y1 };
      } else r = one(spec.target || spec);
      if (!r) return null;
      const p = spec.pad === undefined ? 0 : spec.pad, [pt, pr, pb, pl] = Array.isArray(p) ? p : [p, p, p, p];
      r = { x: r.x - pl, y: r.y - pt, w: r.w + pl + pr, h: r.h + pt + pb };
      if (spec.x !== undefined) { r.x = spec.x; } if (spec.w !== undefined) { r.w = spec.w; }
      const x = Math.max(0, r.x), y = Math.max(0, r.y);
      return { x, y, w: Math.min(innerWidth, r.x + r.w) - x, h: Math.min(innerHeight, r.y + r.h) - y };
    })()`);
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

  async recStart(st, label) {
    if (this.rec) throw new Error(`${label} 이미 녹화 중`);
    await this.hide();
    const frames = [];
    const off = this.cdp.on('Page.screencastFrame', this.s, p => {
      frames.push({ t: p.metadata.timestamp, data: p.data, vw: p.metadata.deviceWidth, vh: p.metadata.deviceHeight });
      this.cdp.send('Page.screencastFrameAck', { sessionId: p.sessionId }, this.s).catch(() => {});
    });
    await this.cdp.send('Page.startScreencast', { format: 'jpeg', quality: 88, maxWidth: this.vw * 2, maxHeight: this.vh * 2 }, this.s);
    this.rec = { frames, off, clip: await this.clipRect(st.clip), name: st.name || 'clip' };
    if (st.clip && !this.rec.clip) throw new Stop(`${label} 녹화 영역을 찾지 못함`);
    this.note(`${label} 녹화 시작`); await sleep(500);
  }

  async recStop(st, label) {
    if (!this.rec) throw new Error(`${label} 녹화 중이 아님`);
    await sleep(st.hold ?? 1200);
    await this.cdp.send('Page.stopScreencast', {}, this.s); this.rec.off();
    const { frames, clip } = this.rec; const name = st.name || this.rec.name; this.rec = null;
    await this.js(`__cap.unmark()`);
    if (frames.length < 2) throw new Error(`${label} 녹화된 화면이 없음(창이 가려져 있었을 수 있음)`);
    const v = await encode(this.cdp, frames, clip, this.vw, this.vh);
    await this.cdp.send('Target.activateTarget', { targetId: this.page.targetId }).catch(() => {});
    const file = path.join(this.outDir, name + '.' + (v.mime.includes('mp4') ? 'mp4' : 'webm'));
    fs.writeFileSync(file, Buffer.from(v.b64, 'base64'));
    this.files.push({ name, kind: 'video', file, width: v.w, height: v.h, durationMs: v.ms, mime: v.mime });
    this.note(`${label} 영상: ${file} (${v.w}×${v.h}, ${(v.ms / 1000).toFixed(1)}초)`);
  }
}

// 받아 둔 화면 프레임을 같은 브라우저 안의 canvas + MediaRecorder로 영상 파일로 만든다(ffmpeg 불필요)
async function encode(cdp, frames, clip, vw, vh) {
  const pg = await openPage(cdp, 800, 600);
  await cdp.send('Target.activateTarget', { targetId: pg.targetId }).catch(() => {});
  const t0 = frames[0].t;
  const list = frames.map(f => ({ t: Math.round((f.t - t0) * 1000), d: f.data }));
  const total = list[list.length - 1].t + 300;
  const ev = async expr => {
    const r = await cdp.send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true }, pg.s, total + 60000);
    if (r.exceptionDetails) throw new Error('영상 만들기 실패: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  };
  await ev(`window.__f = ${JSON.stringify(list)}; true`);
  const out = await ev(`(async () => {
    const mime = ['video/mp4;codecs=avc1.42E01E', 'video/mp4', 'video/webm;codecs=vp9', 'video/webm'].find(t => MediaRecorder.isTypeSupported(t));
    const imgs = await Promise.all(__f.map(f => new Promise(r => { const i = new Image(); i.onload = () => r(i); i.src = 'data:image/jpeg;base64,' + f.d; })));
    const k = imgs[0].naturalWidth / ${vw};
    const c = ${JSON.stringify(clip)};
    const sx = c ? c.x * k : 0, sy = c ? c.y * k : 0, sw = c ? c.w * k : imgs[0].naturalWidth, sh = c ? c.h * k : imgs[0].naturalHeight;
    const cv = document.createElement('canvas'); cv.width = Math.round(sw / 2) * 2; cv.height = Math.round(sh / 2) * 2;
    document.body.appendChild(cv); const g = cv.getContext('2d');
    const rec = new MediaRecorder(cv.captureStream(30), { mimeType: mime, videoBitsPerSecond: 8e6 });
    const parts = []; rec.ondataavailable = e => e.data.size && parts.push(e.data);
    const done = new Promise(r => rec.onstop = r);
    const draw = i => g.drawImage(imgs[i], sx, sy, sw, sh, 0, 0, cv.width, cv.height);
    draw(0); rec.start(250);
    const start = performance.now();
    await new Promise(res => { const tick = () => {
      const el = performance.now() - start; let i = 0;
      while (i + 1 < __f.length && __f[i + 1].t <= el) i++;
      draw(i);
      if (el < ${total}) setTimeout(tick, 16); else res();
    }; tick(); });
    rec.stop(); await done;
    const blob = new Blob(parts, { type: mime });
    const b64 = await new Promise(r => { const fr = new FileReader(); fr.onload = () => r(fr.result.split(',')[1]); fr.readAsDataURL(blob); });
    return { mime, b64, w: cv.width, h: cv.height, ms: ${total} };
  })()`);
  await cdp.send('Target.closeTarget', { targetId: pg.targetId }).catch(() => {});
  return out;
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

(async () => {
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
