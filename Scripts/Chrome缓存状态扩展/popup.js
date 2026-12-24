const METRICS_URL = 'http://127.0.0.1:18923/metrics';
const FETCH_TIMEOUT_MS = 2500;
let lastData = null;

function render(d) {
  document.getElementById('text').textContent = d.text || '';
  const ramEl = document.getElementById('ram');
  if (d.ram_active) {
    ramEl.textContent = '当前标签页缓存：内存盘 ✓ ' + (d.cache_dir || '');
    ramEl.style.color = '#5bd18b';
  } else if (d.chrome_running) {
    ramEl.textContent = '当前标签页缓存：磁盘缓存（未启用内存盘）';
    ramEl.style.color = '#ff9f43';
  } else {
    ramEl.textContent = '当前标签页缓存：未检测到 Chrome';
    ramEl.style.color = '#9aa4b2';
  }
  const total = Number(d.ram_total_mib || 0);
  const free = Math.round(Number(d.ram_avail_mib || 0));
  const used = Math.max(0, Math.round(total - free));
  const cache = Math.round(Number(d.cache_mib || 0));
  const other = Math.round(Number(d.ram_other_mib || 0));
  const limit = Math.round(Number(d.chrome_cache_limit_mib || 0));
  const target = Math.round(Number(d.ram_free_target_mib || 0));
  const pending = Number(d.ram_pending_resize || 0) ? '｜待调整(Chrome退出后)' : '';
  document.getElementById('sub').textContent =
    `Chrome缓存 ${cache} · 其它项目 ${other} MiB｜已用 ${used} · 剩余 ${free}（共 ${total} MiB）` +
    `｜余量目标 ${target} · 缓存上限 ${limit} MiB` +
    `｜系统可用 ${Number(d.mem_avail_mib || 0).toFixed(0)} MiB${pending}`;
}

function refresh() {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), FETCH_TIMEOUT_MS);
  fetch(METRICS_URL, { cache: 'no-store', signal: ctl.signal })
    .then(r => {
      clearTimeout(timer);
      return r.ok ? r.json() : Promise.reject(new Error('http ' + r.status));
    })
    .then(d => {
      lastData = d;
      render(d);
    })
    .catch(() => {
      clearTimeout(timer);
      if (lastData) {
        // 指标服务偶发繁忙/重启：保留上次成功数据，不误报“未连接”
        document.getElementById('text').textContent =
          '指标服务响应慢，重试中…（上次：' + (lastData.text || '') + '）';
      } else {
        document.getElementById('text').textContent = '未连接本机指标服务 127.0.0.1:18923';
        document.getElementById('ram').textContent = '';
        document.getElementById('sub').textContent = '';
      }
    });
}
refresh();
setInterval(refresh, 2000);
