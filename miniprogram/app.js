App({
  onLaunch() {
    const defaultUrl = 'https://shizheng-kb.onrender.com'
    const saved = String(wx.getStorageSync('BASE_URL') || '').trim()
    const localHosts = ['127.0.0.1', 'localhost', '0.0.0.0', '10.100.72.76']
    const cachedLocalUrl = localHosts.some(host => saved.includes(host))

    // 每次启动默认回到线上服务，避免旧的本地调试地址残留导致请求失败；
    // 如需本地联调，可在模拟器「我的 → 接口地址（调试）」中临时手动切换。
    if (!saved || cachedLocalUrl) {
      wx.setStorageSync('BASE_URL', defaultUrl)
    }
  },
  onError(err) {
    const msg = String(err || '').toLowerCase()
    if (msg.includes('timeout')) {
      console.warn('[app timeout ignored]', err)
      return
    }
    console.error(err)
  },
  onUnhandledRejection(res) {
    const reason = res && res.reason ? String(res.reason) : String(res || '')
    if (reason.toLowerCase().includes('timeout')) {
      console.warn('[promise timeout ignored]', reason)
      return
    }
    console.error('[unhandled rejection]', res)
  }
})