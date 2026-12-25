const api = require('../../utils/api')

const RECORD_KEY = 'ESSAY_REVIEW_RECORDS'
const MAX_RECORD_ANSWER_CHARS = 10000

function safeHtml(html) {
  if (!html) return '<p>暂无内容</p>'
  return String(html).replace(/target="_blank"/g, '')
}

function statusClass(status) {
  const value = String(status || '')
  if (value.includes('部分')) return 'status-partial'
  if (value.includes('未命中')) return 'status-miss'
  if (value.includes('材料外')) return 'status-outside'
  if (value.includes('命中')) return 'status-hit'
  return 'status-unknown'
}

function normalizeReviewReport(report) {
  if (!report || typeof report !== 'object') return null
  const questions = Array.isArray(report.questions) ? report.questions.map((question, index) => {
    const item = question && typeof question === 'object' ? question : {}
    const points = Array.isArray(item.key_points) ? item.key_points.map((point, index) => {
      if (typeof point === 'string') return { point, key: `kp${index}`, status: '未结构化', statusClass: 'status-unknown' }
      const value = point && typeof point === 'object' ? point : {}
      return { ...value, key: `kp${index}`, statusClass: statusClass(value.status) }
    }) : []
    const problems = Array.isArray(item.problems)
      ? item.problems
      : (item.problems ? [item.problems] : [])
    const hasScore = item.score !== null && item.score !== undefined && item.score !== ''
    return { ...item, displayId: item.id || index + 1, displayScore: hasScore ? item.score : '待评', key_points: points, problems }
  }) : []
  return { ...report, questions }
}

// 检查图片分辨率:合并多次 wx.getImageInfo 调用,全部检查但只提示一次
function warnSmallImages(files) {
  const paths = (files || []).map(file => file.path || file.tempFilePath || '').filter(Boolean)
  let warned = false
  paths.forEach(path => wx.getImageInfo({
    src: path,
    success: info => {
      if (!warned && (info.width < 800 || info.height < 800)) {
        warned = true
        wx.showToast({ title: '部分图片较小，识别可能不准', icon: 'none' })
      }
    }
  }))
}

function userMessage(err) {
  const raw = err && typeof err === 'object' ? (err.message || err.errMsg || '') : err
  const msg = String(raw || '')
  if (msg.includes('额度') || msg.includes('insufficient') || msg.includes('余额')) return 'AI额度不足，请稍后再试'
  if (msg.includes('401')) return 'AI服务认证失败'
  if (msg.includes('403')) return 'AI模型暂无权限'
  if (msg.includes('413') || msg.includes('过大')) return '文件过大，请控制在25MB以内'
  if (msg.includes('timeout') || msg.includes('超时')) return '处理耗时较长，请稍后重试'
  return msg || '处理失败，请稍后重试'
}

function formatTime(date) {
  const pad = n => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function saveRecord(topic, answer) {
  const records = wx.getStorageSync(RECORD_KEY) || []
  const text = String(answer || '')
  const next = [{
    id: Date.now(),
    topic: topic || '未填写题目',
    time: formatTime(new Date()),
    summary: text.replace(/<[^>]+>/g, '').slice(0, 80),
    answer: text.slice(0, MAX_RECORD_ANSWER_CHARS)
  }].concat(Array.isArray(records) ? records : []).slice(0, 20)
  wx.setStorageSync(RECORD_KEY, next)
}

Page({
  data: {
    reviewKind: 'full',
    paperTitle: '',
    paperText: '',
    paperFilePath: '',
    paperFileToken: '',
    paperFileName: '',
    answerText: '',
    answerImages: [],
    materialImages: [],
    referenceText: '',
    referenceFileToken: '',
    referenceFileName: '',
    fullReview: null,
    selectedQuestionIndex: 0,
    selectedQuestion: null,
    essayTopic: '',
    essayImage: '',
    essayImages: [],
    essayExtractedText: '',
    essayAnswer: '',
    essayAnswerHtml: '',
    uploadProgressText: '',
    reviewing: false,
    reviewMode: 'fast'
  },

  onLoad() {
    this.restoreDraft()
  },

  restoreDraft() {
    const draft = wx.getStorageSync('ESSAY_REVIEW_DRAFT')
    if (!draft || typeof draft !== 'object') return
    const next = {}
    if (draft.paperTitle) next.paperTitle = draft.paperTitle
    if (draft.paperText) next.paperText = draft.paperText
    if (draft.answerText) next.answerText = draft.answerText
    if (draft.referenceText) next.referenceText = draft.referenceText
    if (draft.essayTopic) next.essayTopic = draft.essayTopic
    if (Object.keys(next).length) this.setData(next)
  },

  scheduleDraftSave() {
    if (this._draftTimer) clearTimeout(this._draftTimer)
    this._draftTimer = setTimeout(() => {
      wx.setStorageSync('ESSAY_REVIEW_DRAFT', {
        paperTitle: this.data.paperTitle,
        paperText: this.data.paperText,
        answerText: this.data.answerText,
        referenceText: this.data.referenceText,
        essayTopic: this.data.essayTopic
      })
    }, 400)
  },

  onUnload() {
    if (this._draftTimer) clearTimeout(this._draftTimer)
  },

  onShow() {
    const result = wx.getStorageSync('PAPER_UPLOAD_RESULT')
    if (!result) return
    wx.removeStorageSync('PAPER_UPLOAD_RESULT')
    if (result.type === 'essay-reference') {
      return this.setData({
        referenceFileToken: result.paper_id || '',
        referenceFileName: result.filename || '已选参考答案',
        referenceText: ''
      })
    }
    if (result.type !== 'essay-paper') return
    this.setData({
      paperFilePath: '',
      paperFileToken: result.paper_id || '',
      paperFileName: result.filename || '已选择手机本地试卷',
      paperText: '',
      fullReview: null,
      selectedQuestion: null,
      selectedQuestionIndex: 0
    })
  },

  setReviewKind(e) {
    if (this.data.reviewing) return
    const kind = e.currentTarget.dataset.kind === 'image' ? 'image' : 'full'
    if (kind === this.data.reviewKind) return
    // 两种模式共用结果展示区，切换时必须完整清理上一模式的报告状态。
    this.setData({
      reviewKind: kind,
      essayAnswer: '',
      essayAnswerHtml: '',
      essayExtractedText: '',
      fullReview: null,
      selectedQuestion: null,
      selectedQuestionIndex: 0
    })
  },

  onPaperTitleInput(e) { this.setData({ paperTitle: e.detail.value }); this.scheduleDraftSave() },
  onPaperTextInput(e) {
    const value = e.detail.value
    const patch = { paperText: value }
    if (String(value || '').trim()) {
      patch.paperFilePath = ''
      patch.paperFileToken = ''
      patch.paperFileName = ''
    }
    this.setData(patch)
    this.scheduleDraftSave()
  },
  onAnswerInput(e) { this.setData({ answerText: e.detail.value }); this.scheduleDraftSave() },
  onReferenceTextInput(e) {
    const value = e.detail.value
    const patch = { referenceText: value, referenceFileToken: '' }
    if (String(value || '').trim()) patch.referenceFileName = ''
    this.setData(patch)
    this.scheduleDraftSave()
  },
  onTopicInput(e) { this.setData({ essayTopic: e.detail.value }); this.scheduleDraftSave() },

  chooseAnswerImages() {
    if (this.data.reviewing) return
    wx.chooseMedia({
      count: 9,
      mediaType: ['image'],
      sourceType: ['album'],
      sizeType: ['compressed'],
      success: (res) => {
        const files = (res.tempFiles || []).slice(0, 9)
        if (!files.length) return
        if (files.some(file => file.size && file.size > 7 * 1024 * 1024)) {
          return wx.showToast({ title: '单张答案图片不能超过7MB', icon: 'none' })
        }
        this.setData({
          answerImages: files.map(file => ({
            path: file.tempFilePath,
            name: file.name || '答案图片',
            size: file.size || 0
          }))
        })
        warnSmallImages(files)
      }
    })
  },

  removeAnswerImage(e) {
    if (this.data.reviewing) return
    const index = Number(e.currentTarget.dataset.index)
    const answerImages = this.data.answerImages.slice()
    if (Number.isInteger(index) && index >= 0) answerImages.splice(index, 1)
    this.setData({ answerImages })
  },

  moveAnswerImage(e) {
    if (this.data.reviewing) return
    const index = Number(e.currentTarget.dataset.index)
    const direction = e.currentTarget.dataset.direction === 'up' ? -1 : 1
    const target = index + direction
    const answerImages = this.data.answerImages.slice()
    if (index < 0 || target < 0 || target >= answerImages.length) return
    const current = answerImages[index]
    answerImages[index] = answerImages[target]
    answerImages[target] = current
    this.setData({ answerImages })
  },

  choosePaperFile() {
    if (this.data.reviewing) return
    wx.showActionSheet({
      itemList: ['相册图片', '拍照图片', '微信聊天文件'],
      success: (res) => {
        if (res.tapIndex === 0) return this.chooseMaterialImages(['album'])
        if (res.tapIndex === 1) return this.chooseMaterialImages(['camera'])
        this.chooseChatPaperFile()
      }
    })
  },

  chooseMaterialImages(source) {
    const isCamera = source[0] === 'camera'
    const existing = this.data.materialImages || []
    if (isCamera && existing.length >= 9) {
      return wx.showToast({ title: '最多选择9张材料图片', icon: 'none' })
    }
    wx.chooseMedia({
      count: isCamera ? 1 : 9,
      mediaType: ['image'],
      sourceType: source,
      sizeType: ['compressed'],
      success: (res) => {
        const files = (res.tempFiles || []).slice(0, 9)
        if (!files.length) return
        if (files.some(file => file.size && file.size > 7 * 1024 * 1024)) return wx.showToast({ title: '单张材料图片不能超过7MB', icon: 'none' })
        const mapped = files.map(file => ({ path: file.tempFilePath, name: file.name || '材料图片', size: file.size || 0 }))
        const nextImages = isCamera ? existing.concat(mapped).slice(0, 9) : mapped
        this.setData({
          paperFilePath: '',
          paperFileToken: '',
          paperFileName: '',
          materialImages: nextImages
        })
        warnSmallImages(files)
      }
    })
  },

  removeMaterialImage(e) {
    if (this.data.reviewing) return
    const index = Number(e.currentTarget.dataset.index)
    const materialImages = this.data.materialImages.slice()
    if (Number.isInteger(index) && index >= 0) materialImages.splice(index, 1)
    this.setData({ materialImages })
  },

  moveMaterialImage(e) {
    if (this.data.reviewing) return
    const index = Number(e.currentTarget.dataset.index)
    const target = index + (e.currentTarget.dataset.direction === 'up' ? -1 : 1)
    const materialImages = this.data.materialImages.slice()
    if (index < 0 || target < 0 || target >= materialImages.length) return
    const current = materialImages[index]
    materialImages[index] = materialImages[target]
    materialImages[target] = current
    this.setData({ materialImages })
  },

  openReferencePicker() {
    this.chooseChatReferenceFile()
  },

  chooseChatPaperFile() {
    if (!wx.chooseMessageFile) {
      return wx.showToast({ title: '当前微信版本不支持聊天文件选择', icon: 'none' })
    }
    wx.chooseMessageFile({
      count: 1,
      type: 'file',
      extension: ['pdf', 'docx', 'txt', 'md'],
      success: (res) => {
        const file = res.tempFiles && res.tempFiles[0]
        if (!file || !file.path) return
        if (file.size && file.size > 25 * 1024 * 1024) {
          return wx.showToast({ title: '文件超过25MB', icon: 'none' })
        }
        this.setData({
          paperFilePath: file.path,
          paperFileToken: '',
          paperFileName: file.name || '已选择整套试卷',
          paperText: '',
          materialImages: [],
          fullReview: null,
          selectedQuestion: null,
          selectedQuestionIndex: 0
        })
      },
      fail: (err) => {
        if (!String(err && err.errMsg || '').includes('cancel')) {
          wx.showToast({ title: '未能选择文件', icon: 'none' })
        }
      }
    })
  },

  chooseChatReferenceFile() {
    if (!wx.chooseMessageFile) return wx.showToast({ title: '当前版本不支持聊天文件', icon: 'none' })
    wx.chooseMessageFile({
      count: 1,
      type: 'file',
      extension: ['pdf', 'docx', 'txt', 'md'],
      success: async (res) => {
        const file = res.tempFiles && res.tempFiles[0]
        if (!file || !file.path) return
        if (file.size && file.size > 25 * 1024 * 1024) return wx.showToast({ title: '文件超过25MB', icon: 'none' })
        wx.showLoading({ title: '读取参考答案', mask: true })
        let errorToast = ''
        try {
          const result = await api.uploadPaperFile(file.path, (p) => {
            wx.showLoading({ title: `上传中 ${p}%`, mask: true })
          })
          if (result.error) {
            errorToast = userMessage(result.error).slice(0, 28)
            return
          }
          this.setData({ referenceFileToken: result.paper_id || '', referenceFileName: file.name || '已选参考答案', referenceText: '' })
        } catch (err) {
          errorToast = userMessage(err).slice(0, 28)
        } finally {
          wx.hideLoading()
          if (errorToast) wx.showToast({ title: errorToast, icon: 'none' })
        }
      }
    })
  },

  // 多图 OCR 并行执行(并发上限 3),按原顺序汇总结果,任一失败立即抛错
  async ocrImagesInParallel(items, label) {
    const total = items.length
    const results = new Array(total).fill('')
    let done = 0
    const worker = async (index) => {
      const ocr = await api.ocrEssayImage(items[index].path, { page: String(index + 1) }, (p) => {
        this.setData({ uploadProgressText: `正在上传${label} ${index + 1}/${total} ${p}%` })
      })
      if (ocr.error) throw new Error(`第${index + 1}张${label}：${userMessage(ocr.error)}`)
      done += 1
      this.setData({ uploadProgressText: `正在识别${label} ${done}/${total}` })
      if (ocr.text) results[index] = ocr.text
    }
    let cursor = 0
    const runners = Array.from({ length: Math.min(3, total) }, async () => {
      while (cursor < total) {
        const index = cursor
        cursor += 1
        await worker(index)
      }
    })
    await Promise.all(runners)
    return results
  },

  async submitFullReview() {
    if (this.data.reviewing) return
    if (!this.data.paperFilePath && !this.data.paperFileToken && !this.data.materialImages.length && this.data.paperText.trim().length < 20) {
      return wx.showToast({ title: '请上传或粘贴材料与题目', icon: 'none' })
    }
    this.setData({ reviewing: true, fullReview: null, selectedQuestion: null, selectedQuestionIndex: 0, essayAnswer: '', essayAnswerHtml: '', uploadProgressText: '' })
    wx.showLoading({ title: this.data.answerImages.length ? '识别答案图片' : (this.data.answerText.trim() ? '整套批改中' : '生成参考答案'), mask: true })
    let errorToast = ''
    try {
      let imageMaterial = ''
      if (this.data.materialImages.length) {
        const materialParts = await this.ocrImagesInParallel(this.data.materialImages, '材料图片')
        imageMaterial = materialParts.map((text, index) => text ? `第${index + 1}页材料：\n${text}` : '').filter(Boolean).join('\n\n')
      }
      let imageAnswer = ''
      if (this.data.answerImages.length) {
        const ocrParts = await this.ocrImagesInParallel(this.data.answerImages, '答案图片')
        imageAnswer = ocrParts.map((text, index) => text ? `第${index + 1}页答案：\n${text}` : '').filter(Boolean).join('\n\n')
        if (!imageAnswer.trim()) throw new Error('答案图片未识别出文字，请换清晰图片重试')
      }
      const payload = {
        topic: this.data.paperTitle.trim(),
        paper_text: [this.data.paperText.trim(), imageMaterial].filter(Boolean).join('\n\n'),
        paper_id: this.data.paperFileToken,
        reference_text: this.data.referenceText.trim(),
        reference_id: this.data.referenceFileToken,
        answers: [this.data.answerText.trim(), imageAnswer].filter(Boolean).join('\n\n')
      }
      const result = this.data.paperFilePath
        ? await api.reviewEssaySet(this.data.paperFilePath, payload, (p) => {
            this.setData({ uploadProgressText: `上传试卷中 ${p}%` })
          })
        : await api.reviewEssaySetText(payload)
      if (result.error) {
        errorToast = userMessage(result.error).slice(0, 28)
        return
      }
      const answer = result.answer || ''
      const normalizedReport = normalizeReviewReport(result.report)
      this.setData({
        fullReview: normalizedReport,
        selectedQuestionIndex: 0,
        selectedQuestion: normalizedReport && normalizedReport.questions.length ? normalizedReport.questions[0] : null,
        essayAnswer: answer,
        essayAnswerHtml: safeHtml(result.html || answer)
      })
      if (answer) saveRecord(this.data.paperTitle || '申论整套批改', answer)
    } catch (err) {
      errorToast = userMessage(err).slice(0, 28)
    } finally {
      wx.hideLoading()
      this.setData({ reviewing: false, uploadProgressText: '' })
      if (errorToast) wx.showToast({ title: errorToast, icon: 'none' })
    }
  },

  selectQuestion(e) {
    const index = Number(e.currentTarget.dataset.index)
    const questions = this.data.fullReview && this.data.fullReview.questions
    if (!Array.isArray(questions) || index < 0 || index >= questions.length) return
    this.setData({ selectedQuestionIndex: index, selectedQuestion: questions[index] })
  },

  setReviewMode(e) {
    if (this.data.reviewing) return
    const mode = e.currentTarget.dataset.mode === 'deep' ? 'deep' : 'fast'
    this.setData({ reviewMode: mode })
  },

  chooseEssayImage(e) {
    if (this.data.reviewing) return wx.showToast({ title: '正在识别，请稍候', icon: 'none' })
    const isCamera = e.currentTarget.dataset.source === 'camera'
    const source = isCamera ? ['camera'] : ['album']
    const existing = this.data.essayImages || []
    if (isCamera && existing.length >= 9) {
      return wx.showToast({ title: '最多选择9张作文图片', icon: 'none' })
    }
    wx.chooseMedia({
      count: isCamera ? 1 : 9,
      mediaType: ['image'],
      sourceType: source,
      sizeType: ['compressed'],
      success: (res) => {
        const files = (res.tempFiles || []).slice(0, 9)
        if (!files.length) return
        if (files.some(file => file.size && file.size > 5 * 1024 * 1024)) {
          return wx.showToast({ title: '单张图片超过5MB，请裁剪后上传', icon: 'none' })
        }
        const mapped = files.map(file => ({ path: file.tempFilePath, name: file.name || '作文图片', size: file.size || 0 }))
        const nextImages = isCamera ? existing.concat(mapped).slice(0, 9) : mapped
        this.setData({
          essayImage: nextImages[0].path,
          essayImages: nextImages,
          essayExtractedText: '',
          essayAnswer: '',
          essayAnswerHtml: ''
        })
        warnSmallImages(files)
      }
    })
  },

  removeEssayImage(e) {
    if (this.data.reviewing) return
    const index = Number(e.currentTarget.dataset.index)
    const essayImages = this.data.essayImages.slice()
    if (Number.isInteger(index) && index >= 0) essayImages.splice(index, 1)
    this.setData({
      essayImages,
      essayImage: essayImages.length ? essayImages[0].path : ''
    })
  },

  moveEssayImage(e) {
    if (this.data.reviewing) return
    const index = Number(e.currentTarget.dataset.index)
    const direction = e.currentTarget.dataset.direction === 'up' ? -1 : 1
    const target = index + direction
    const essayImages = this.data.essayImages.slice()
    if (index < 0 || target < 0 || target >= essayImages.length) return
    const current = essayImages[index]
    essayImages[index] = essayImages[target]
    essayImages[target] = current
    this.setData({ essayImages, essayImage: essayImages[0].path })
  },

  async startEssayReview() {
    if (this.data.reviewing) return
    const images = this.data.essayImages || []
    if (!images.length) return wx.showToast({ title: '请先选择作文图片', icon: 'none' })
    this.setData({
      reviewing: true,
      essayExtractedText: '',
      essayAnswer: '',
      essayAnswerHtml: '',
      fullReview: null,
      selectedQuestion: null,
      selectedQuestionIndex: 0,
      uploadProgressText: ''
    })
    wx.showLoading({ title: images.length > 1 ? '识别多页作文' : '图片批改中', mask: true })
    let errorToast = ''
    try {
      let data
      if (images.length === 1) {
        data = await api.reviewEssayImage(images[0].path, {
          topic: this.data.essayTopic || '',
          mode: this.data.reviewMode
        }, (p) => {
          this.setData({ uploadProgressText: `上传中 ${p}%` })
        })
      } else {
        const parts = await this.ocrImagesInParallel(images, '作文图片')
        const essay = parts.map((text, index) => text ? `第${index + 1}页作文：\n${text}` : '').filter(Boolean).join('\n\n')
        if (essay.length < 50) throw new Error('多张图片未识别出足够文字，请上传更清晰的照片')
        this.setData({ essayExtractedText: essay })
        this.setData({ uploadProgressText: '整合多页并批改' })
        data = await api.reviewEssayText({ topic: this.data.essayTopic || '', essay })
      }
      if (data.error) {
        errorToast = userMessage(data.error).slice(0, 28)
        return
      }
      const answer = data.answer || ''
      this.setData({ essayAnswer: answer, essayAnswerHtml: safeHtml(data.html || answer) })
      if (answer) saveRecord(this.data.essayTopic, answer)
    } catch (err) {
      errorToast = userMessage(err).slice(0, 28)
    } finally {
      wx.hideLoading()
      this.setData({ reviewing: false, uploadProgressText: '' })
      if (errorToast) wx.showToast({ title: errorToast, icon: 'none' })
    }
  },

  copyEssayAnswer() {
    if (!this.data.essayAnswer) return
    if (this.data.essayAnswer.length > 800000) {
      return wx.showModal({ title: '内容较长', content: '批改结果超过剪贴板上限，建议使用导出 Word/PDF', showCancel: false })
    }
    wx.setClipboardData({
      data: this.data.essayAnswer,
      success() { wx.showToast({ title: '批改结果已复制', icon: 'success' }) }
    })
  },

  exportReview(e) {
    if (!this.data.essayAnswer || this.data.reviewing) return
    const format = e.currentTarget.dataset.format === 'pdf' ? 'pdf' : 'docx'
    wx.showLoading({ title: '生成文件', mask: true })
    api.exportEssay({
      title: this.data.paperTitle || this.data.essayTopic || '申论批改结果',
      answer: this.data.essayAnswer,
      format
    }).then((buffer) => {
      const filePath = `${wx.env.USER_DATA_PATH}/essay-review-${Date.now().toString(36)}.${format}`
      wx.getFileSystemManager().writeFile({
        filePath,
        data: buffer,
        success: () => {
          wx.hideLoading()
          wx.openDocument({
            filePath,
            fileType: format,
            showMenu: true,
            fail: () => wx.showToast({ title: '文件已生成', icon: 'success' })
          })
        },
        fail: () => {
          wx.hideLoading()
          wx.showToast({ title: '保存失败', icon: 'none' })
        }
      })
    }).catch((err) => {
      wx.hideLoading()
      wx.showToast({ title: userMessage(err).slice(0, 28), icon: 'none' })
    })
  }
})
