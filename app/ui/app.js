'use strict';

const LABEL = { ok: '正常', warn: '注意', fail: '异常', info: '信息' };
const GROUPS = {
    kernel: '内核与风扇', coolercontrol: '内核与风扇',
    ipv6_service: '容器与网络', container_ipv6: '容器与网络', hostlink: '容器与网络',
    dnsmasq: '容器与网络', openclash: '容器与网络',
    ssserver: '跳板与代理', lucky: '跳板与代理',
    container_ts: 'Tailscale', host_ts: 'Tailscale',
    official_backup: '备份与系统', snapshots: '备份与系统', dd_backup: '备份与系统',
    failed_units: '备份与系统', disks: '备份与系统',
};
const GROUP_ORDER = ['内核与风扇', '容器与网络', '跳板与代理', 'Tailscale', '备份与系统', '其它'];

const $ = (s) => document.querySelector(s);
let DATA = { about: {}, items: [] };
let tab = 'check';
let loadTimer = null, guardTimer = null, loadPaused = false, acPoll = null;

const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

async function api(path, opts) {
    const r = await fetch(path, opts);
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return await r.json();
}

function kvRows(pairs) {
    return pairs.map(([k, v]) =>
        `<div class="kv-row"><span>${esc(k)}</span><b>${v}</b></div>`).join('');
}

function tbl(head, rows) {
    return '<thead><tr>' + head.map((h) => `<th>${esc(h)}</th>`).join('') + '</tr></thead><tbody>' +
        rows.map((r) => '<tr>' + r.map((c) => `<td>${c}</td>`).join('') + '</tr>').join('') +
        '</tbody>';
}

function dot(status) {
    return `<i class="d ${esc(status)}"></i>`;
}

/* ------------------------------------------------------------------ 自检 */

function field(label, value) {
    if (!value) return '';
    return `<div class="f"><span class="k">${label}</span><div class="v">${esc(value)}</div></div>`;
}

function helpHtml(h) {
    if (!h || !(h.what || h.check || h.causes || h.fix || (h.docs && h.docs.length))) {
        return '<div class="doc"><p class="none">这一项没有更多说明。</p></div>';
    }
    let d = '<div class="doc">';
    d += field('', h.what);
    d += field('怎么判断的', h.check);
    d += field('常见原因', h.causes);
    d += field('怎么修', h.fix);
    if (h.docs && h.docs.length) {
        d += '<div class="f"><span class="k">相关文章</span><div class="v docs">' +
            h.docs.map((x) => esc(x)).join('<br>') + '</div></div>';
    }
    return d + '</div>';
}

function rowHtml(it) {
    const canFix = it.fixable && it.status !== 'ok';
    return `<li class="row ${it.status}" data-i="${it.id}">
      <div class="line">
        ${dot(it.status)}
        <span class="t">${esc(it.title)}</span>
        <span class="lbl ${it.status}">${LABEL[it.status] || it.status}</span>
        <span class="sp"></span>
        ${canFix ? `<button class="btn tiny fix" data-id="${it.id}">修复</button>` : ''}
        <button class="more" title="说明">?</button>
      </div>
      <div class="dsc">${esc(it.detail)}</div>
      <div class="panel"><div class="panel-in">${helpHtml(it.help)}<div class="run"></div></div></div>
    </li>`;
}

function renderCheck(data) {
    DATA = data;
    $('#sub').textContent = `${data.host || ''} · 内核 ${data.kernel || ''} · ${data.time || ''}`;
    const s = data.summary || {};
    $('#stat').innerHTML =
        `${dot('ok')}${s.ok || 0}<i class="sep"></i>${dot('warn')}${s.warn || 0}<i class="sep"></i>${dot('fail')}${s.fail || 0}`;

    const by = {};
    (data.items || []).forEach((it) => {
        const g = GROUPS[it.id] || '其它';
        (by[g] = by[g] || []).push(it);
    });
    let html = '';
    for (const g of GROUP_ORDER) {
        if (!by[g]) continue;
        html += `<div class="group">${esc(g)}</div><ul class="list">` +
            by[g].map(rowHtml).join('') + '</ul>';
    }
    $('#list').innerHTML = html || '<ul class="list"><li class="empty">没有结果。</li></ul>';
}

async function loadCheck() {
    try {
        renderCheck(await api('api/check'));
    } catch (e) {
        $('#list').innerHTML = '<ul class="list"><li class="empty">自检失败：' + esc(e.message) + '</li></ul>';
    }
}

function stepsHtml(res) {
    if (!res) return '';
    let h = res.message ? `<p class="note">${esc(res.message)}</p>` : '';
    if (res.steps) {
        for (const sec of res.steps) {
            h += '<div class="step"><span class="sec">' + esc(sec.section) + '</span>';
            for (const c of sec.cmds) {
                h += `<div class="cmd ${c.rc === 0 ? 'ok' : 'bad'}"><code>${esc(c.cmd)}</code>` +
                     `<span class="rc">${c.rc === 0 ? '成功' : '退出码 ' + c.rc}</span></div>`;
            }
            h += '</div>';
        }
    }
    return h;
}

/* ------------------------------------------------------------------ 负载 */

function acBadge(a) {
    const st = a.status;
    const cls = st === 'ok' ? 'ok' : (st === 'timeout' ? 'warn' : 'fail');
    const text = st === 'ok' ? '正常' : (st === 'timeout' ? '探针超时' : '进程不在');
    return `<span class="badge ${cls}">${text}</span> <span class="mono">${a.probe ? a.probe.ms : '-'} ms</span>`;
}

function renderLoad(d) {
    $('#l-sub').textContent = `${d.uptime} · ${d.time} 更新`;
    $('#l-load').textContent = d.load.map((x) => x.toFixed(2)).join('  /  ');
    $('#l-cores').innerHTML = kvRows([
        ['核心', d.cores],
        ['CPU 空闲', (d.cpu.idle || 0) + '%'],
        ['iowait', (d.cpu.iowait || 0) + '%'],
    ]);
    const psi = d.psi || {};
    const p = (k) => {
        const s = psi[k] && psi[k].some ? psi[k].some : {};
        return `${s.avg10 != null ? s.avg10.toFixed(0) : '-'}%`;
    };
    $('#l-cpu').innerHTML = kvRows([
        ['user', (d.cpu.user || 0) + '%'], ['system', (d.cpu.system || 0) + '%'],
        ['idle', (d.cpu.idle || 0) + '%'], ['iowait', (d.cpu.iowait || 0) + '%'],
    ]);
    $('#l-psi').innerHTML = kvRows([
        ['PSI io（10s）', p('io')], ['PSI cpu（10s）', p('cpu')], ['PSI 内存（10s）', p('memory')],
    ]);
    const m = d.mem || {};
    $('#l-mem').innerHTML = kvRows([
        ['已用', `${m.used_mb} / ${m.total_mb} MB`],
        ['可用', `${m.available_mb} MB`],
        ['Swap', `${m.swap_used_mb} / ${m.swap_total_mb} MB`],
        ['Committed', `${m.committed_mb} MB`],
        ['脏页', `${m.dirty_mb} MB`],
    ]);
    const a = d.appcenter || {};
    $('#l-ac').innerHTML = acBadge(a);
    $('#l-ac2').innerHTML = kvRows([
        ['RSS', `${a.rss_mb || 0} MB`], ['线程', a.threads || 0],
        ['连续失败', a.consecutive_failures || 0],
    ]);

    $('#l-disks').innerHTML = tbl(['盘', '用途', 'busy', '读', '写'], (d.disks || []).map((x) => [
        `<span class="mono">${esc(x.name)}</span>`, esc(x.role || ''),
        `${x.busy}%`, `${x.read_kbs} KB/s`, `${x.write_kbs} KB/s`,
    ]));
    $('#l-topcpu').innerHTML = tbl(['进程', 'PID', 'CPU'], (d.top_cpu || []).map((x) => [
        esc(x.name), `<span class="mono">${x.pid}</span>`, `${x.pcpu}%`,
    ]));
    $('#l-topio').innerHTML = tbl(['进程', '读', '写'], (d.top_io || []).map((x) => [
        esc(x.name), `${x.read_kbs} KB/s`, `${x.write_kbs} KB/s`,
    ]));
    const net = d.net || {};
    const nr = [];
    Object.keys(net).forEach((k) => nr.push([k, `↓ ${net[k].rx_kbs} / ↑ ${net[k].tx_kbs} KB/s`]));
    $('#l-net').innerHTML = nr.length ? kvRows(nr) : '<div class="kv-row"><span>无</span></div>';
    const ds = d.dstate || [];
    $('#l-dstate').innerHTML = ds.length
        ? ds.map((x) => `<div class="kv-row"><span>${esc(x.name)}</span><b class="mono">${x.pid}</b></div>`).join('')
        : '<div class="kv-row"><span>无</span><b>0</b></div>';
}

async function loadLoad() {
    try { renderLoad(await api('api/load')); }
    catch (e) { $('#l-sub').textContent = '读取失败：' + e.message; }
}

/* ------------------------------------------------------------------ 守护 */

function renderGuard(a, log) {
    $('#g-sub').textContent = '应用中心状态';
    const st = a.status;
    const cls = st === 'ok' ? 'ok' : (st === 'timeout' ? 'warn' : 'fail');
    const text = st === 'ok' ? '正常' : (st === 'timeout' ? '探针超时' : '进程不在');
    $('#g-status').innerHTML =
        `<span class="badge ${cls}">${text}</span>` +
        `<span class="mono">探针 ${a.probe ? a.probe.ms : '-'} ms / HTTP ${a.probe ? (a.probe.code || '-') : '-'}</span>`;

    const th = a.thresholds || {};
    const rssWarn = a.rss_mb > th.rss_mb;
    const thWarn = a.threads > th.threads;
    $('#g-kv').innerHTML = kvRows([
        ['PID', a.pid || '-'],
        ['RSS', `<span class="${rssWarn ? 'warn' : ''}">${a.rss_mb} MB</span>`],
        ['线程数', `<span class="${thWarn ? 'warn' : ''}">${a.threads}</span>`],
        ['连续失败', a.consecutive_failures || 0],
    ]);
    $('#g-th').innerHTML =
        `参考线（只提示，不自动处理）：RSS ${th.rss_mb} MB · 线程 ${th.threads} · 探针 ${th.probe_sec} 秒`;

    const items = log || [];
    $('#g-log').innerHTML = items.length ? items.slice().reverse().map((x) => {
        let payload = x.payload || '';
        try {
            const o = JSON.parse(payload);
            payload = `status=${o.status} rss=${o.rss_mb}MB threads=${o.threads} ms=${o.probe ? o.probe.ms : '-'}`;
        } catch (e) { /* 保持原样 */ }
        return `<div class="log-row"><span class="mono">${esc(x.time)}</span>` +
               `<span class="badge ${x.event === 'manual_restart' ? 'warn' : 'info'}">${esc(x.event)}</span>` +
               `<span class="log-note">${esc(x.note || '')} ${esc(payload)}</span></div>`;
    }).join('') : '<p class="none">还没有事件。</p>';
}

async function loadGuard() {
    try {
        const [a, l] = await Promise.all([api('api/appcenter'), api('api/guardlog')]);
        renderGuard(a, l.items);
    } catch (e) {
        $('#g-sub').textContent = '读取失败：' + e.message;
    }
}

async function restartAC() {
    if (!confirm('重启应用中心？期间商店/应用窗口会短暂 502，通常 30 秒内恢复。')) return;
    const b = $('#g-restart');
    b.disabled = true; b.textContent = '重启中…';
    $('#g-run').innerHTML = '<p class="running">已发送重启，等待探针恢复…</p>';
    try {
        const r = await api('api/appcenter/restart', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
        });
        $('#g-run').innerHTML = `<p class="note">systemctl rc=${r.rc}</p>`;
    } catch (e) {
        $('#g-run').innerHTML = '<p class="bad">' + esc(e.message) + '</p>';
    }
    let n = 0;
    clearInterval(acPoll);
    acPoll = setInterval(async () => {
        n++;
        try {
            const a = await api('api/appcenter');
            if (a.status === 'ok') {
                clearInterval(acPoll);
                b.disabled = false; b.textContent = '重启应用中心';
                $('#g-run').innerHTML = '<p class="note">已恢复。</p>';
                loadGuard();
                return;
            }
        } catch (e) { /* 继续等 */ }
        if (n > 40) {
            clearInterval(acPoll);
            b.disabled = false; b.textContent = '重启应用中心';
            $('#g-run').innerHTML = '<p class="bad">60 秒内未恢复，请查看事件日志。</p>';
        }
    }, 1500);
}

/* ------------------------------------------------------------------ 交互 */

function setTab(t) {
    tab = t;
    document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === t));
    ['check', 'load', 'guard'].forEach((x) =>
        document.getElementById('tab-' + x).classList.toggle('hide', x !== t));
    clearInterval(loadTimer); clearInterval(guardTimer);
    if (t === 'load' && !loadPaused) {
        loadLoad();
        loadTimer = setInterval(loadLoad, 3000);
    }
    if (t === 'guard') {
        loadGuard();
        guardTimer = setInterval(loadGuard, 5000);
    }
}

document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));

document.addEventListener('click', async (ev) => {
    const tabBtn = ev.target.closest('.tab');
    if (tabBtn) return;
    const more = ev.target.closest('.more');
    if (more) { ev.target.closest('.row').classList.toggle('open'); return; }
    const fix = ev.target.closest('.fix');
    if (fix) {
        const row = fix.closest('.row');
        row.classList.add('open');
        const run = row.querySelector('.run');
        fix.disabled = true; fix.textContent = '修复中';
        run.innerHTML = '<p class="running">正在执行…</p>';
        try {
            run.innerHTML = stepsHtml(await api('api/repair', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: fix.dataset.id }),
            }));
        } catch (e) {
            run.innerHTML = '<p class="bad">修复请求失败：' + esc(e.message) + '</p>';
        }
        fix.textContent = '已执行';
        await loadCheck();
        const again = document.querySelector('.row[data-i="' + fix.dataset.id + '"]');
        if (again) again.classList.add('open');
    }
});

$('#recheck').addEventListener('click', loadCheck);
$('#fixall').addEventListener('click', async () => {
    if (!confirm('只处理当前异常、且能自动修的项。继续？')) return;
    const b = $('#fixall');
    b.disabled = true; b.textContent = '修复中';
    try {
        openSheet('<h2>一键修复</h2>' + stepsHtml(await api('api/repair', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: 'all' }),
        })));
    } catch (e) {
        openSheet('<h2>一键修复</h2><p class="bad">请求失败：' + esc(e.message) + '</p>');
    }
    b.disabled = false; b.textContent = '一键修复';
    await loadCheck();
});

$('#g-restart').addEventListener('click', restartAC);

$('#l-pause').addEventListener('click', () => {
    loadPaused = !loadPaused;
    $('#l-pause').textContent = loadPaused ? '继续' : '暂停';
    clearInterval(loadTimer);
    if (!loadPaused) { loadLoad(); loadTimer = setInterval(loadLoad, 3000); }
});

function openSheet(html) {
    $('#sheetbody').innerHTML = html;
    $('#sheet').classList.add('open');
    $('#dim').classList.add('open');
}
function closeSheet() {
    $('#sheet').classList.remove('open');
    $('#dim').classList.remove('open');
}
$('#sheetx').addEventListener('click', closeSheet);
$('#dim').addEventListener('click', closeSheet);

$('#about').addEventListener('click', async () => {
    if (!DATA.about || !DATA.about.intro) {
        try { DATA = await api('api/check'); } catch (e) { /* ignore */ }
    }
    const a = DATA.about || {};
    let h = `<h2>${esc(a.title || '飞牛自检助手')}</h2>`;
    h += a.intro ? `<p class="lead">${esc(a.intro)}</p>` : '';
    h += field('怎么用', a.how);
    h += field('修复顺序', a.order);
    h += a.note ? `<p class="note">${esc(a.note)}</p>` : '';
    openSheet(h);
});

$('#foot').textContent = '自检项与修复动作只针对本机既有服务；负载与探针只读，重启需手动确认。';

loadCheck();
setTab('load');
