// 状态显示已迁移至标签栏最右侧工具栏图标；本脚本仅清理旧版网页浮层并监听版本升级。
(function () {
  const ID = 'wb-ram-hud';
  const old = document.getElementById(ID);
  if (old) old.remove();
  // 版本取 manifest 实际版本，禁止写死（写死旧版本会每 3s 轮询并尝试重载扩展）
  function checkUpgrade() {
    fetch('http://127.0.0.1:18923/metrics', { cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(); })
      .then(function (d) {
        var cur = (chrome.runtime.getManifest && chrome.runtime.getManifest().version) || '';
        if (cur && d.ext_version && d.ext_version !== cur) {
          try { chrome.runtime.reload(); } catch (e) { /* content script 无重载权限：忽略 */ }
        }
      })
      .catch(function () {});
  }
  setInterval(checkUpgrade, 30000);
})();
