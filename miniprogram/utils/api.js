const { uploadTo, getJson, postJson, getBaseUrl, ensureUserId, friendlyError, decodeUtf8 } = require('./request')

module.exports = {
  reviewEssayImage: (path, data, onProgress) => uploadTo('/api/essay/image-review', path, data || {}, 'file', 240000, onProgress),
  ocrEssayImage: (path, data, onProgress) => uploadTo('/api/essay/ocr-image', path, data || {}, 'file', 240000, onProgress),
  uploadPaperFile: (path, onProgress) => uploadTo('/api/essay/paper-upload', path, {}, 'file', 180000, onProgress),
  reviewEssayText: (data) => postJson('/api/essay/review', data || {}, 300000),
  exportEssay: (data) => new Promise((resolve, reject) => {
    wx.request({
      url: getBaseUrl() + '/api/essay/export',
      method: 'POST',
      data: data || {},
      timeout: 120000,
      responseType: 'arraybuffer',
      header: { 'content-type': 'application/json', 'X-User-Id': ensureUserId() },
      success(res) {
        if (res.statusCode >= 200 && res.statusCode < 300) return resolve(res.data)
        let body = {}
        if (res.data instanceof ArrayBuffer) {
          try { body = JSON.parse(decodeUtf8(res.data) || '{}') } catch (e) { body = {} }
        } else if (res.data && typeof res.data === 'object') {
          body = res.data
        }
        reject(new Error(friendlyError(res.statusCode, body) || '导出失败'))
      },
      fail(err) {
        const errMsg = String((err && err.errMsg) || err || '')
        const isTimeout = errMsg.toLowerCase().includes('timeout')
        reject(new Error(isTimeout ? '导出超时，请稍后重试' : '网络请求失败'))
      }
    })
  }),
  reviewEssaySet: (path, data, onProgress) => uploadTo('/api/essay/full-review', path, data || {}, 'file', 480000, onProgress),
  reviewEssaySetText: (data) => postJson('/api/essay/full-review', data || {}, 480000),

  // 真题库（国考行政执法卷 · 逐题答案）
  listExamPapers: () => getJson('/api/exam/papers', {}, 20000),
  getExamPaper: (paperId) => getJson(`/api/exam/papers/${encodeURIComponent(paperId)}`, {}, 20000),
  generateExamAnswer: (paperId, qid, force) => postJson(
    `/api/exam/papers/${encodeURIComponent(paperId)}/questions/${encodeURIComponent(qid)}/answer`,
    { force: !!force },
    300000
  ),
  imitateExam: (data) => postJson('/api/exam/imitate', data || {}, 300000),
  generateExamPaperAnswers: (paperId, force) => postJson(
    `/api/exam/papers/${encodeURIComponent(paperId)}/generate-all`,
    { force: !!force },
    60000
  ),
  getExamGenerateStatus: (paperId) => getJson(
    `/api/exam/papers/${encodeURIComponent(paperId)}/generate-status`,
    {},
    20000
  ),
  importExamFile: (path, formData, onProgress) => uploadTo('/api/exam/import', path, formData || {}, 'file', 300000, onProgress)
}