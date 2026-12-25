const api = require('../../utils/api')
const { getBaseUrl } = require('../../utils/request')

const ORDERED_TYPES = ['归纳概括', '综合分析', '提出对策', '应用文', '大作文', '其他']

function unique(list) {
  const seen = {}
  const out = []
  ;(list || []).forEach(item => {
    if (!item || seen[item]) return
    seen[item] = true
    out.push(item)
  })
  return out
}

function toNumber(value, fallback) {
  const num = Number(value)
  return Number.isFinite(num) ? num : fallback
}

// 优先直接使用列表接口返回的摘要字段(避免 N+1 拉取全套材料),兼容旧后端时再回退 detail
function buildPaper(summary, detail) {
  const hasDetail = detail && Array.isArray(detail.questions)
  const questions = hasDetail ? detail.questions : []
  const types = Array.isArray(summary.types)
    ? unique(summary.types.filter(Boolean))
    : unique(questions.map(item => item && item.type).filter(Boolean))
  const questionCount = hasDetail ? questions.length : toNumber(summary.question_count, 0)
  const totalScore = hasDetail
    ? questions.reduce((sum, item) => sum + toNumber(item && item.max_score, 0), 0)
    : toNumber(summary.total_score, 0)
  const answered = hasDetail
    ? questions.filter(item => String((item && item.reference_answer) || '').trim()).length
    : toNumber(summary.answered_count, 0)
  return {
    id: summary.id,
    year: toNumber(summary.year, 0),
    paper: summary.paper || '行政执法',
    title: summary.title || `${summary.year}年国家公务员考试申论（行政执法类）`,
    questionCount,
    totalScore,
    answered,
    types,
    pending: questionCount === 0,
    verified: !!summary.verified,
    statusText: questionCount === 0
      ? '题目待导入'
      : `${answered}/${questionCount} 题已备答案`
  }
}

Page({
  data: {
    papers: [],
    list: [],
    years: [],
    types: [],
    paperChips: [{ value: '', label: '全部' }],
    yearChips: [{ value: 0, label: '全部' }],
    typeChips: [{ value: '', label: '全部' }],
    paperFilter: '',
    yearFilter: 0,
    typeFilter: '',
    loading: true,
    error: '',
    baseUrl: ''
  },

  onShow() {
    this.loadPapers()
  },

  onPullDownRefresh() {
    this.loadPapers(true)
  },

  async loadPapers(fromPull) {
    if (this._loading) return
    const pull = fromPull === true
    this._loading = true
    if (!pull) this.setData({ loading: true, error: '', baseUrl: getBaseUrl() })
    try {
      const index = await api.listExamPapers()
      if (!index || index.error) throw new Error((index && index.error) || '加载失败')
      const summaries = Array.isArray(index.papers) ? index.papers : []
      const needDetail = summaries.filter(item => !Array.isArray(item.types))
      const detailById = {}
      if (needDetail.length) {
        const details = await Promise.all(
          needDetail.map(item => api.getExamPaper(item.id).catch(() => null))
        )
        details.forEach(item => {
          if (item && !item.error && item.paper && item.paper.id) detailById[item.paper.id] = item
        })
      }

      const papers = summaries.map(item => buildPaper(item, detailById[item.id]))
      const paperNames = unique(papers.map(item => item.paper).filter(Boolean))
      const years = unique(papers.map(item => item.year).filter(Boolean)).sort((a, b) => b - a)
      const allTypes = unique(papers.reduce((acc, item) => acc.concat(item.types), []))
      const orderedTypes = ORDERED_TYPES
        .filter(type => allTypes.indexOf(type) >= 0)
        .concat(allTypes.filter(type => ORDERED_TYPES.indexOf(type) < 0))

      this.setData({
        papers,
        years,
        types: orderedTypes,
        paperChips: [{ value: '', label: '全部' }].concat(paperNames.map(name => ({ value: name, label: name }))),
        yearChips: [{ value: 0, label: '全部' }].concat(years.map(year => ({ value: year, label: `${year}年` }))),
        typeChips: [{ value: '', label: '全部' }].concat(orderedTypes.map(type => ({ value: type, label: type }))),
        loading: false,
        error: ''
      })
      this.applyFilter()
    } catch (err) {
      this.setData({
        loading: false,
        baseUrl: getBaseUrl(),
        error: String((err && err.message) || err || '加载失败')
      })
    } finally {
      this._loading = false
      if (pull) wx.stopPullDownRefresh()
    }
  },

  applyFilter() {
    const papers = this.data.papers || []
    const paperFilter = this.data.paperFilter || ''
    const yearFilter = Number(this.data.yearFilter) || 0
    const typeFilter = this.data.typeFilter || ''
    const list = papers.filter(item => {
      if (paperFilter && item.paper !== paperFilter) return false
      if (yearFilter && Number(item.year) !== yearFilter) return false
      if (typeFilter && item.types.indexOf(typeFilter) < 0) return false
      return true
    })
    this.setData({ list })
  },

  selectPaper(e) {
    const value = e.currentTarget.dataset.value || ''
    if (value === this.data.paperFilter) return
    this.setData({ paperFilter: value }, () => this.applyFilter())
  },

  selectYear(e) {
    const value = Number(e.currentTarget.dataset.value) || 0
    if (value === this.data.yearFilter) return
    this.setData({ yearFilter: value }, () => this.applyFilter())
  },

  selectType(e) {
    const value = e.currentTarget.dataset.value || ''
    if (value === this.data.typeFilter) return
    this.setData({ typeFilter: value }, () => this.applyFilter())
  },

  openPaper(e) {
    const id = e.currentTarget.dataset.id
    if (!id) return
    wx.navigateTo({ url: `/pages/exam-detail/exam-detail?paper=${encodeURIComponent(id)}` })
  }
})