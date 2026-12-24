// 工具栏图标（标签栏最右侧）：上行数字=已用 MiB，下行绿色数字=剩余 MiB。
// 右上角圆点：绿色=当前浏览器走内存盘，橙色=磁盘缓存。悬停显示完整指标，点击显示详情。
// 不注入任何网页 DOM。
const METRICS_URL = 'http://127.0.0.1:18923/metrics';
const VERSION = '1.3.1';
const FETCH_TIMEOUT_MS = 3000;

function drawIcon(used, free, ramActive) {
  const c = new OffscreenCanvas(64, 64);
  const g = c.getContext('2d');
  g.fillStyle = '#14161a';
  g.beginPath();
  g.roundRect(2, 2, 60, 60, 12);
  g.fill();
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  g.font = 'bold 24px -apple-system,BlinkMacSystemFont,sans-serif';
  g.fillStyle = '#f2f4f8';
  g.fillText(String(used), 32, 19);
  g.fillStyle = '#5bd18b';
  g.fillText(String(free), 32, 46);
  // 右上角状态点：绿=内存盘，橙=磁盘缓存
  g.fillStyle = ramActive ? '#5bd18b' : '#ff9f43';
  g.beginPath();
  g.arc(52, 12, 6, 0, Math.PI * 2);
  g.fill();
  return g.getImageData(0, 0, 64, 64);
}

async function fetchMetrics() {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), FETCH_TIMEOUT_MS);
  try {
    const r = await fetch(METRICS_URL, { cache: 'no-store', signal: ctl.signal });
    if (!r.ok) throw new Error('http ' + r.status);
    return await r.json();
  } finally {
    clearTimeout(timer);
  }
}

async function tick() {
  try {
    const d = await fetchMetrics();
    if (d.ext_version && d.ext_version !== VERSION) {
      chrome.runtime.reload();
      return;
    }
    const total = Number(d.ram_total_mib || 0);
    const free = Math.round(Number(d.ram_avail_mib || 0));
    const used = Math.max(0, Math.round(total - free));
    const ramActive = Boolean(d.ram_active);
    await chrome.action.setIcon({ imageData: drawIcon(used, free, ramActive) });
    await chrome.action.setBadgeText({ text: '' });
    const badge = d.chrome_running ? (ramActive ? ' [内存盘]' : ' [磁盘缓存]') : '';
    await chrome.action.setTitle({ title: (d.text || '') + badge });
  } catch (e) {
    await chrome.action.setTitle({ title: '缓存状态：未连接 127.0.0.1:18923' });
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create('tick', { periodInMinutes: 1 });
  tick();
});
chrome.alarms.onAlarm.addListener((a) => { if (a.name === 'tick') tick(); });
chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create('tick', { periodInMinutes: 1 });
  tick();
});
tick();
