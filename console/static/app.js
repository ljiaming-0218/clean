// 知识入库控制台前端。
// 渲染原则：所有输入框的值都存在 state 里，重绘时原样还原；
// 轮询只在服务端数据变化时重绘，并保留焦点、光标与滚动位置；输入法组字期间不重绘。

const VIEW_NAMES = ['overview', 'collect', 'review', 'publish', 'search'];
const POLL_MS = 2500;
const TOKEN_WARN = 380;

const store = {
  get(key, fallback) {
    try { return JSON.parse(localStorage.getItem(`clean.${key}`)) ?? fallback; } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(`clean.${key}`, JSON.stringify(value)); } catch { /* 存储不可用时忽略 */ }
  },
};

const initialView = location.hash.slice(1);

const state = {
  view: VIEW_NAMES.includes(initialView) ? initialView : 'overview',
  config: 'sandbox',
  data: null,
  reviews: [],
  quality: null,
  chunks: null,
  jobs: [],
  loaded: false,
  loadError: '',
  // 概览
  pageFilter: 'all',
  pageCategory: 'all',
  pageQuery: '',
  // 核验
  review: store.get('review', null),
  selectedChunk: null,
  sideFilter: 'todo',
  sideQuery: '',
  chunkFilter: 'all',
  chunkQuery: '',
  evidence: '',
  lastEvidence: store.get('lastEvidence', ''),
  editing: null,
  seen: store.get('seen', {}),
  // 采集
  captureUrl: '',
  linksText: '',
  linksPrefix: '',
  linksMessage: '',
  linksBusy: false,
  // 检索
  search: null,
  searchQuery: '',
  searchChapter: '',
  searchLimit: '5',
  searching: false,
  // 发布
  indexInfo: null,
  vectorInfo: null,
  // 任务栏
  dockOpen: false,
  selectedJob: null,
  jobDetail: null,
  // 渲染控制
  dataKey: '',
  composing: false,
  pendingRender: false,
};

/* ---------- 工具函数 ---------- */

const esc = (value) => String(value ?? '').replace(/[&<>"']/g,
  (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
const short = (value, size = 12) => (value ? String(value).slice(0, size) : '—');
const clock = (value) => (value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—');
const ago = (seconds) => {
  const delta = Math.max(0, Math.round(Date.now() / 1000 - seconds));
  if (delta < 60) return `${delta} 秒前`;
  if (delta < 3600) return `${Math.floor(delta / 60)} 分钟前`;
  return `${Math.floor(delta / 3600)} 小时前`;
};
const lines = (text) => String(text || '').split('\n').map((item) => item.trim()).filter(Boolean);
const configName = () => (state.config === 'project' ? '正式库' : '沙箱');

const KIND_LABELS = {
  prose_section: '正文', prose: '正文', table_row: '表格行', table: '表格',
  image: '图片', figure: '配图', diagram: '图示',
};
const kindLabel = (kind) => KIND_LABELS[kind] || kind || '—';

const STATUS = {
  reviewing: { label: '待核验', tone: 'warn' },
  ready: { label: '待发布', tone: 'info' },
  published: { label: '已上线', tone: 'ok' },
  empty: { label: '无内容', tone: '' },
};

function badge(tone, text, title = '') {
  return `<span class="badge ${tone}"${title ? ` title="${esc(title)}"` : ''}>${esc(text)}</span>`;
}

function chips(name, options, current) {
  return `<div class="chips">${options.map(([value, label]) =>
    `<button class="chip ${current === value ? 'on' : ''}" data-action="set" data-key="${name}"
       data-value="${esc(value)}">${esc(label)}</button>`).join('')}</div>`;
}

function progress(done, total) {
  return `<span class="progress"><progress max="${Math.max(total, 1)}" value="${done}"></progress>
    <span class="muted">${done}/${total}</span></span>`;
}

function sourceLink(url, anchor, text) {
  const base = String(url || '').split('#')[0];
  if (!base) return '';
  const hash = anchor ? `#${encodeURIComponent(anchor)}` : '';
  const directive = text ? `${hash ? '' : '#'}:~:text=${encodeURIComponent(text)}` : '';
  return `${base}${hash}${directive}`;
}

function pageLabel(item) {
  if (!item) return '—';
  if (item.label) return item.label;
  const bits = [item.category, item.group, item.variant].filter(Boolean);
  const title = item.title || item.slug || (item.file || '').split('/').pop() || '未命名';
  return bits.length ? `${title}（${bits.join(' / ')}）` : title;
}
const pageTitle = (item) => item?.title || item?.slug || (item?.file || '').split('/').pop() || '未命名';
const pageContext = (item) => [item?.category, item?.group, item?.variant].filter(Boolean).join(' / ');

/* ---------- 派生数据 ---------- */

const publishedIds = () => new Set(state.data?.active?.chunk_ids || []);
const qualityByFile = () => new Map((state.quality?.pages || [])
  .filter((item) => item.file).map((item) => [item.file, item]));

function pageStatus(review, published = publishedIds()) {
  if (!review || !review.chunks) return 'empty';
  if (review.approved < review.chunks) return 'reviewing';
  return (review.chunk_ids || []).every((id) => published.has(id)) ? 'published' : 'ready';
}

function pages() {
  const quality = qualityByFile();
  const published = publishedIds();
  return state.reviews.map((review) => {
    const extra = quality.get(review.file) || {};
    return { ...extra, ...review, label: extra.label || review.label,
             category: extra.category || review.category, group: extra.group || review.group,
             variant: extra.variant || review.variant, quality: extra,
             status: pageStatus(review, published) };
  });
}

const approvedReviews = () => state.reviews.filter((item) => item.chunks > 0 && item.approved === item.chunks);

function pageProblems(page) {
  const q = page.quality || {};
  const out = [];
  if (q.stale_path) out.push(['err', '路径失效']);
  if (q.count_mismatch) out.push(['err', '块数不符']);
  if (q.ids_mismatch) out.push(['err', 'ID 不符']);
  if (q.over_tokens) out.push(['err', `超长 ${q.over_tokens}`]);
  if (q.empty_chunks) out.push(['err', `空块 ${q.empty_chunks}`]);
  if (q.figures_missing) out.push(['err', `缺图 ${q.figures_missing}`]);
  if (q.bad_assets) out.push(['err', `资产失效 ${q.bad_assets}`]);
  if (q.issue_count) out.push(['warn', `待确认 ${q.issue_count}`]);
  if (q.brace_unbalanced) out.push(['', `括号不配对 ${q.brace_unbalanced}`]);
  if (q.duplicate_text) out.push(['', `重复文本 ${q.duplicate_text}`]);
  return out;
}
const pageHasProblem = (page) => page.quality?.priority === 'must' || (page.quality?.issue_count || 0) > 0;

const seenKey = (chunk) => `${state.chunks?.review || ''}::${chunk?.chunk_id || ''}`;
const isSeen = (chunk) => Boolean(state.seen[seenKey(chunk)]);
const missingFigure = (chunk) => (chunk?.figures || []).some(
  (figure) => figure && typeof figure === 'object' && !figure.asset_id);
const chunkProblems = (chunk) => {
  const out = [];
  if ((chunk.issues || []).length) out.push(['warn', `${chunk.issues.length} 待确认`]);
  if ((chunk.token_estimate || 0) > TOKEN_WARN) out.push(['err', '超长']);
  if (missingFigure(chunk)) out.push(['err', '缺图']);
  return out;
};

function visibleChunks() {
  const all = state.chunks?.review === state.review ? state.chunks?.chunks || [] : [];
  const query = state.chunkQuery.trim().toLowerCase();
  return all.filter((chunk) => {
    if (state.chunkFilter === 'problem' && !chunkProblems(chunk).length) return false;
    if (state.chunkFilter === 'pending' && chunk.review_status === 'approved') return false;
    if (state.chunkFilter === 'approved' && chunk.review_status !== 'approved') return false;
    if (state.chunkFilter === 'unseen' && isSeen(chunk)) return false;
    if (!query) return true;
    return [chunk.chunk_id, chunk.source_label, chunk.kind, chunk.content,
      (chunk.raw_lines || []).join('\n'), (chunk.issues || []).join('\n')]
      .join('\n').toLowerCase().includes(query);
  });
}

/* ---------- 网络 ---------- */

async function request(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({ error: response.statusText }));
  if (!response.ok) throw new Error(body.error || response.statusText);
  return body;
}
const getJSON = (path) => request(path);
const postJSON = (path, payload) => request(path, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
});
const withConfig = (path) => `${path}${path.includes('?') ? '&' : '?'}config=${encodeURIComponent(state.config)}`;

/* ---------- 提示 ---------- */

function toast(tone, text, action) {
  const box = document.createElement('div');
  box.className = `toast ${tone}`;
  box.innerHTML = `<span>${esc(text)}</span>${action
    ? `<button class="link-btn" data-action="${esc(action.action)}" data-id="${esc(action.id || '')}">${esc(action.label)}</button>` : ''}
    <button class="link-btn close" data-action="dismiss-toast" title="关闭">×</button>`;
  document.getElementById('toasts').appendChild(box);
  setTimeout(() => box.remove(), tone === 'err' ? 12000 : 5000);
}

/* ---------- 公共片段 ---------- */

function configNotice() {
  return state.config === 'project'
    ? '<div class="notice err">当前目标库是 <b>正式库</b>：发布和回退会直接影响线上检索。</div>'
    : '<div class="notice">当前目标库是 <b>沙箱</b>：发布只写入沙箱数据，不影响正式库。</div>';
}

function nextStep() {
  const all = pages();
  const must = all.filter((item) => item.quality?.priority === 'must').length;
  const reviewing = all.filter((item) => item.status === 'reviewing').length;
  const ready = all.filter((item) => item.status === 'ready').length;
  if (!all.length) return { tone: '', text: '还没有任何页面。先去采集网页。', view: 'collect', label: '去采集' };
  if (must) return { tone: 'err', text: `${must} 个页面有必须修复的问题（超长、缺图、路径失效等）。`, view: 'overview-must', label: '只看这些页面' };
  if (ready) return { tone: 'info', text: `${ready} 个页面已批准但还没上线。合并并发布后才能被检索到。`, view: 'publish', label: '去发布' };
  if (reviewing) return { tone: 'warn', text: `${reviewing} 个页面等待核验批准。`, view: 'review', label: '开始核验' };
  return { tone: 'ok', text: '所有页面都已上线。可以去检索验证效果。', view: 'search', label: '去检索' };
}

/* ---------- 概览 ---------- */

function overviewView() {
  const all = pages();
  const counts = { reviewing: 0, ready: 0, published: 0, empty: 0 };
  all.forEach((item) => { counts[item.status] += 1; });
  const pendingChunks = all.reduce((sum, item) => sum + Math.max(0, item.chunks - item.approved), 0);
  const active = state.data?.active;
  const next = nextStep();
  const categories = [...new Set(all.map((item) => item.category).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b, 'zh-CN'));
  const query = state.pageQuery.trim().toLowerCase();
  const visible = all.filter((item) => {
    if (state.pageFilter === 'problem' && !pageHasProblem(item)) return false;
    if (['reviewing', 'ready', 'published'].includes(state.pageFilter) && item.status !== state.pageFilter) return false;
    if (state.pageFilter === 'must' && item.quality?.priority !== 'must') return false;
    if (state.pageCategory !== 'all' && item.category !== state.pageCategory) return false;
    if (!query) return true;
    return [pageLabel(item), item.slug, item.source_url, item.file].join('\n').toLowerCase().includes(query);
  });
  const step = (view, num, label, sub) => `<button class="step" data-action="goto" data-view="${view}">
      <span class="step-num">${num}</span><span class="step-label">${label}</span><span class="muted">${sub}</span></button>`;
  const rows = visible.map((item) => {
    const status = STATUS[item.status];
    const problems = pageProblems(item);
    return `<tr>
      <td>
        <button class="link-btn strong" data-action="open-review" data-file="${esc(item.file)}">${esc(pageTitle(item))}</button>
        <div class="muted small">${esc(pageContext(item))}</div>
      </td>
      <td>${badge(status.tone, status.label)}</td>
      <td>${progress(item.approved, item.chunks)}</td>
      <td>${problems.length ? problems.map(([tone, text]) => badge(tone, text)).join(' ') : '<span class="muted">—</span>'}</td>
      <td class="nowrap">
        <button class="btn sm" data-action="open-review" data-file="${esc(item.file)}">核验</button>
        ${item.source_url ? `<a class="btn sm ghost" href="${esc(item.source_url)}" target="_blank" rel="noreferrer">原文</a>` : ''}
      </td>
    </tr>`;
  }).join('') || '<tr><td colspan="5" class="empty">没有符合条件的页面。</td></tr>';

  return `<div class="page-head"><h2>概览</h2></div>
    <div class="next ${next.tone}">
      <span><b>下一步：</b>${esc(next.text)}</span>
      <button class="btn primary sm" data-action="goto" data-view="${next.view}">${esc(next.label)}</button>
    </div>
    <div class="steps">
      ${step('collect', all.length, '已采集页面', '采集')}
      ${step('review', counts.reviewing, '待核验页面', `${pendingChunks} 块待批准`)}
      ${step('publish', counts.ready, '待发布页面', '合并后发布')}
      ${step('search', active?.chunks ?? '—', `${configName()}在线块数`, `${counts.published} 页已上线`)}
    </div>
    <section class="card">
      <div class="toolbar">
        ${chips('pageFilter', [['all', '全部'], ['reviewing', '待核验'], ['ready', '待发布'],
          ['published', '已上线'], ['problem', '有问题'], ['must', '必须修']], state.pageFilter)}
        <select data-bind="pageCategory">
          <option value="all">全部分类</option>
          ${categories.map((name) => `<option value="${esc(name)}" ${state.pageCategory === name ? 'selected' : ''}>${esc(name)}</option>`).join('')}
        </select>
        <input type="search" id="page-query" data-bind="pageQuery" data-live placeholder="搜索标题、URL 或文件名" value="${esc(state.pageQuery)}">
        <span class="muted small">${visible.length} / ${all.length}</span>
      </div>
      <div class="table-wrap" id="page-table" data-keep-scroll>
        <table>
          <thead><tr><th>页面</th><th>状态</th><th>批准进度</th><th>问题</th><th></th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </section>`;
}

/* ---------- 采集 ---------- */

function collectView() {
  const urls = lines(state.linksText);
  const snapshots = state.data?.workspace?.snapshots || [];
  const running = state.jobs.filter((job) => ['run', 'batch', 'clean'].includes(job.command) && job.status === 'running');
  return `<div class="page-head"><h2>采集</h2>
      <p class="muted">采集只生成待核验的分块，不会发布。已采集且内容没变的页面会自动跳过。</p></div>
    ${running.length ? `<div class="next info"><span>${running.length} 个采集任务正在运行。</span>
      <button class="btn sm" data-action="open-dock">查看日志</button></div>` : ''}
    <div class="grid-2">
      <section class="card">
        <h3>采集单个网页</h3>
        <form class="row" data-form="capture">
          <input type="url" id="capture-url" data-bind="captureUrl" placeholder="https://example.com/docs/page.html" value="${esc(state.captureUrl)}">
          <button class="btn primary" type="submit">采集</button>
        </form>
        <h3 class="gap">批量采集</h3>
        <p class="muted small">每行一个链接。也可以先粘贴一个目录页，点「发现子页面」自动补全同目录下的链接。</p>
        <textarea id="links-text" data-bind="linksText" rows="9" placeholder="https://example.com/docs/a.html&#10;https://example.com/docs/b.html">${esc(state.linksText)}</textarea>
        <div class="row">
          <input type="text" id="links-prefix" data-bind="linksPrefix" placeholder="只发现该路径前缀下的链接（可选）" value="${esc(state.linksPrefix)}">
        </div>
        <div class="row">
          <button class="btn" data-action="discover" ${state.linksBusy ? 'disabled' : ''}>${state.linksBusy ? '正在读取页面…' : '发现子页面'}</button>
          <button class="btn" data-action="clear-links" ${urls.length ? '' : 'disabled'}>清空</button>
          <span class="spacer"></span>
          <button class="btn primary" data-action="batch" ${urls.length && !state.linksBusy ? '' : 'disabled'}>采集 ${urls.length} 个链接</button>
        </div>
        ${state.linksMessage ? `<p class="muted small">${esc(state.linksMessage)}</p>` : ''}
      </section>
      <section class="card">
        <h3>最近的快照</h3>
        <p class="muted small">清洗规则调整后，可以对已有快照重新分块，不必重新下载网页。</p>
        ${snapshots.length ? `<ul class="plain-list">${snapshots.map((item) => `<li>
            <div class="grow">
              <a class="trunc" href="${esc(item.source_url)}" target="_blank" rel="noreferrer">${esc(item.source_url)}</a>
              <div class="muted small">${esc(clock(item.captured_at))} · ${esc(item.method || '—')}</div>
            </div>
            <button class="btn sm" data-action="reclean" data-dir="${esc(item.directory)}">重新分块</button>
          </li>`).join('')}</ul>` : '<div class="empty">还没有快照。</div>'}
      </section>
    </div>`;
}

/* ---------- 核验 ---------- */

function reviewSidebar(all) {
  const query = state.sideQuery.trim().toLowerCase();
  const list = all.filter((item) => {
    if (state.sideFilter === 'todo' && item.status !== 'reviewing') return false;
    if (state.sideFilter === 'problem' && !pageHasProblem(item)) return false;
    if (!query) return true;
    return [pageLabel(item), item.slug, item.source_url].join('\n').toLowerCase().includes(query);
  });
  const items = list.map((item) => `<button class="list-item ${item.file === state.review ? 'active' : ''}"
        data-action="open-review" data-file="${esc(item.file)}">
      <span class="dot ${STATUS[item.status].tone}" title="${STATUS[item.status].label}"></span>
      <span class="grow">
        <span class="title">${esc(pageTitle(item))}</span>
        <span class="meta">${esc(pageContext(item) || '—')}</span>
      </span>
      <span class="muted small nowrap">${item.approved}/${item.chunks}</span>
    </button>`).join('') || '<div class="empty small">没有页面。</div>';
  return `<aside class="pane">
      <div class="pane-head">
        ${chips('sideFilter', [['todo', '待核验'], ['problem', '有问题'], ['all', '全部']], state.sideFilter)}
        <input type="search" id="side-query" data-bind="sideQuery" data-live placeholder="搜索页面" value="${esc(state.sideQuery)}">
      </div>
      <div class="pane-body" id="side-list" data-keep-scroll>${items}</div>
    </aside>`;
}

function chunkList(visible, current, total) {
  const items = visible.map((chunk) => {
    const problems = chunkProblems(chunk);
    return `<button class="list-item ${chunk.chunk_id === current?.chunk_id ? 'active' : ''} ${isSeen(chunk) ? 'seen' : ''}"
        data-action="select-chunk" data-id="${esc(chunk.chunk_id)}">
      <span class="dot ${chunk.review_status === 'approved' ? 'ok' : ''}" title="${chunk.review_status === 'approved' ? '已批准' : '待批准'}"></span>
      <span class="grow">
        <span class="title">${esc(chunk.source_label || chunk.chunk_id)}</span>
        <span class="meta">${esc(kindLabel(chunk.kind))} · ${chunk.token_estimate ?? '—'} token
          ${problems.map(([tone, text]) => badge(tone, text)).join(' ')}</span>
      </span>
    </button>`;
  }).join('') || `<div class="empty small">没有符合条件的块。<br>
      <button class="link-btn" data-action="reset-chunk-filter">清除筛选</button></div>`;
  return `<section class="pane">
      <div class="pane-head">
        ${chips('chunkFilter', [['all', '全部'], ['problem', '有问题'], ['pending', '待批准'],
          ['approved', '已批准'], ['unseen', '未看']], state.chunkFilter)}
        <input type="search" id="chunk-query" data-bind="chunkQuery" data-live placeholder="搜索块内容" value="${esc(state.chunkQuery)}">
        <span class="muted small">${visible.length} / ${total} 块</span>
      </div>
      <div class="pane-body" id="chunk-list" data-keep-scroll>${items}</div>
    </section>`;
}

function chunkDetail(chunk, index, count) {
  if (!chunk) return '<section class="pane detail"><div class="empty">选择一个块查看内容。</div></section>';
  const editing = state.editing?.chunkId === chunk.chunk_id ? state.editing : null;
  const approved = chunk.review_status === 'approved';
  const issues = chunk.issues || [];
  const figures = chunk.figures || [];
  const links = chunk.links || [];
  const raw = chunk.raw_lines || [];
  const edits = chunk.edit_log || [];
  const body = editing
    ? `<div class="edit-form">
        <p class="muted small">保存后本块会回到「待批准」，整页需要重新批准。块 ID 和来源信息不会改变。</p>
        <label>入库正文<textarea id="edit-content" data-bind="editing.content" rows="12" spellcheck="false">${esc(editing.content)}</textarea></label>
        <label>别名（每行一个，用于检索同义词）<textarea id="edit-aliases" data-bind="editing.aliases" rows="3" spellcheck="false">${esc(editing.aliases)}</textarea></label>
        <label>修改说明（写入审计记录）<input type="text" id="edit-note" data-bind="editing.note" placeholder="例如：修正时序图消息方向" value="${esc(editing.note)}"></label>
        ${editing.error ? `<p class="field-error">${esc(editing.error)}</p>` : ''}
        <div class="row end">
          <button class="btn" data-action="edit-cancel">取消</button>
          <button class="btn primary" data-action="edit-save" ${editing.saving ? 'disabled' : ''}>${editing.saving ? '提交中…' : '保存修正'}</button>
        </div>
      </div>`
    : `<pre class="content">${esc(chunk.content)}</pre>
      ${(chunk.aliases || []).length ? `<p class="small"><span class="muted">别名：</span>${chunk.aliases.map((item) => badge('', item)).join(' ')}</p>` : ''}`;
  const figureList = figures.map((figure) => {
    const thumb = figure.asset_id
      ? `<img class="thumb" src="/api/asset?id=${encodeURIComponent(figure.asset_id)}" alt="${esc(figure.alt || '配图')}" loading="lazy">`
      : '';
    return `<li>${thumb}<div class="grow">
        <a href="${esc(figure.src)}" target="_blank" rel="noreferrer">${esc(figure.alt || '未命名配图')}</a>
        ${figure.asset_id ? '' : badge('err', '原件未保存')}
        ${figure.ocr_lines?.length ? `<div class="muted small">OCR：${esc(figure.ocr_lines.join(' / '))}</div>` : ''}
      </div></li>`;
  }).join('');
  return `<section class="pane detail">
      <div class="pane-head detail-head">
        <div class="grow">
          <div class="detail-title">${esc(chunk.source_label || chunk.chunk_id)}</div>
          <div class="muted small">${esc((chunk.heading_path || []).join(' › ') || chunk.chapter || '')}</div>
        </div>
        <div class="row tight">
          <button class="btn sm" data-action="chunk-step" data-step="-1" ${index <= 0 ? 'disabled' : ''} title="上一块（K）">↑</button>
          <span class="muted small nowrap">${index + 1} / ${count}</span>
          <button class="btn sm" data-action="chunk-step" data-step="1" ${index >= count - 1 ? 'disabled' : ''} title="下一块（J）">↓</button>
        </div>
      </div>
      <div class="pane-body" id="chunk-detail" data-keep-scroll>
        <div class="row wrap">
          ${badge(approved ? 'ok' : 'warn', approved ? '已批准' : '待批准')}
          ${badge('', kindLabel(chunk.kind))}
          ${badge((chunk.token_estimate || 0) > TOKEN_WARN ? 'err' : '', `${chunk.token_estimate ?? '—'} token`)}
          ${chunk.asset_id ? badge('info', `原件已存 · ${chunk.extraction_method || '图片'}`) : ''}
          <span class="spacer"></span>
          ${editing ? '' : `<button class="btn sm" data-action="edit-chunk" data-id="${esc(chunk.chunk_id)}">修正</button>`}
          <button class="btn sm ghost" data-action="toggle-seen" data-id="${esc(chunk.chunk_id)}">${isSeen(chunk) ? '取消已看' : '标记已看'}</button>
          ${chunk.source_url ? `<a class="btn sm ghost" href="${esc(sourceLink(chunk.source_url, chunk.anchor))}" target="_blank" rel="noreferrer">原文定位</a>` : ''}
        </div>
        ${issues.length ? `<div class="notice warn"><b>待确认：</b><ul>${issues.map((item) => `<li>${esc(item)}</li>`).join('')}</ul></div>` : ''}
        ${chunk.asset_id && !editing ? `<img class="preview" src="/api/asset?id=${encodeURIComponent(chunk.asset_id)}" alt="图片原件" loading="lazy">` : ''}
        ${body}
        ${figures.length ? `<h4>配图（${figures.length}）</h4><ul class="plain-list">${figureList}</ul>` : ''}
        <details><summary>原文行（${raw.length}）</summary><pre>${esc(raw.join('\n') || '（无原文行）')}</pre></details>
        ${links.length ? `<details><summary>页面链接（${links.length}）</summary><ul class="plain-list">${links.map((link) =>
          `<li><a href="${esc(link.url)}" target="_blank" rel="noreferrer">${esc(link.text || link.url)}</a></li>`).join('')}</ul></details>` : ''}
        ${edits.length ? `<details><summary>修改记录（${edits.length}）</summary><ul class="plain-list">${edits.map((entry) =>
          `<li><span class="muted small">${esc(clock(entry.at || entry.edited_at))}</span> ${esc((entry.fields || []).join('、'))} ${esc(entry.note || '')}</li>`).join('')}</ul></details>` : ''}
        <p class="muted small mono">${esc(chunk.chunk_id)}</p>
      </div>
    </section>`;
}

function reviewView() {
  const all = pages();
  if (!all.length) {
    return `<div class="page-head"><h2>核验</h2></div>
      <div class="empty">还没有待核验的页面。<button class="link-btn" data-action="goto" data-view="collect">去采集</button></div>`;
  }
  const page = all.find((item) => item.file === state.review);
  const loaded = state.chunks?.review === state.review;
  const chunks = loaded ? state.chunks.chunks || [] : [];
  const visible = visibleChunks();
  const current = visible.find((item) => item.chunk_id === state.selectedChunk) || visible[0] || null;
  const index = current ? visible.indexOf(current) : -1;
  const approved = chunks.filter((item) => item.review_status === 'approved').length;
  const remaining = chunks.length - approved;
  const approving = state.jobs.some((job) => job.command === 'approve' && job.status === 'running');
  const nextTodo = all.find((item) => item.status === 'reviewing' && item.file !== state.review);
  const warnings = state.chunks?.warnings || [];
  const snapshotDir = String(state.chunks?.snapshot_directory || '').split(/[\\/]/).pop();

  const approveBar = !page ? '' : `<div class="approve-bar">
      <div class="grow">
        <div class="row tight wrap">
          <b class="page-title">${esc(pageTitle(page))}</b>
          ${badge(STATUS[page.status].tone, STATUS[page.status].label)}
          ${progress(approved, chunks.length)}
          ${warnings.length ? badge('warn', `${warnings.length} 条清洗警告`, warnings.join('\n')) : ''}
        </div>
        <div class="muted small">${esc(pageContext(page))}
          ${page.source_url ? `· <a href="${esc(page.source_url)}" target="_blank" rel="noreferrer">打开原文</a>` : ''}
          ${snapshotDir ? '· <button class="link-btn" data-action="reclean" data-dir="' + esc(snapshotDir) + '">重新分块</button>' : ''}</div>
      </div>
      ${remaining > 0 ? `<form class="row tight" data-form="approve">
          <input type="text" id="approval-evidence" data-bind="evidence" placeholder="批准依据：例如 已对照原文核对正文和配图" value="${esc(state.evidence)}">
          ${state.lastEvidence && state.evidence !== state.lastEvidence
            ? `<button class="btn sm ghost" type="button" data-action="reuse-evidence" title="${esc(state.lastEvidence)}">用上次的</button>` : ''}
          <button class="btn primary" type="submit" ${approving ? 'disabled' : ''}>${approving ? '批准中…' : `批准本页 ${remaining} 块`}</button>
        </form>`
        : `<span class="muted small">本页已全部批准</span>`}
      ${nextTodo ? `<button class="btn ghost" data-action="open-review" data-file="${esc(nextTodo.file)}" title="${esc(pageTitle(nextTodo))}">下一份待核验 →</button>` : ''}
    </div>`;

  return `${approveBar}
    <div class="review-layout">
      ${reviewSidebar(all)}
      ${loaded ? chunkList(visible, current, chunks.length) : '<section class="pane"><div class="empty">加载中…</div></section>'}
      ${loaded ? chunkDetail(current, index, visible.length) : '<section class="pane detail"></section>'}
    </div>`;
}

/* ---------- 发布 ---------- */

function publishView() {
  const active = state.data?.active || {};
  const merged = state.data?.workspace?.merged || [];
  const releases = [...(active.releases || [])]
    .sort((a, b) => String(b.published_at || '').localeCompare(String(a.published_at || '')));
  const all = pages();
  const ready = all.filter((item) => item.status === 'ready');
  const approved = approvedReviews();
  const running = (command) => state.jobs.some((job) => job.command === command && job.status === 'running');
  const activeRelease = releases.find((item) => item.release_id === active.release_id);
  const chapters = Object.entries(active.chapters || {});
  const info = state.indexInfo;
  const vector = state.vectorInfo;

  const candidates = merged.map((item, i) => {
    const diff = (item.chunks || 0) - (active.chunks || 0);
    const newChapters = Object.keys(item.chapters || {}).filter((name) => !(name in (active.chapters || {})));
    const newer = !active.error && (diff !== 0 || newChapters.length);
    return `<li>
      <div class="grow">
        <div><b>${item.chunks} 块</b> · ${Object.keys(item.chapters || {}).length} 个章节
          ${i === 0 ? badge('info', '最新') : ''}
          ${newer ? badge('warn', `比在线版本${diff >= 0 ? '多' : '少'} ${Math.abs(diff)} 块`) : badge('', '与在线版本块数相同')}</div>
        ${newChapters.length ? `<div class="small">新增章节：${esc(newChapters.join('、'))}</div>` : ''}
        <div class="muted small">${esc(clock(item.merged_at))} · <span class="mono">${esc(item.file)}</span></div>
      </div>
      <button class="btn ${i === 0 && newer ? 'primary' : ''}" data-action="publish" data-merged="${esc(item.file)}" ${running('publish') ? 'disabled' : ''}>发布到${configName()}</button>
    </li>`;
  }).join('');

  const history = releases.map((item) => `<tr>
      <td class="mono" title="${esc(item.release_id)}">${esc(short(item.release_id, 12))}</td>
      <td>${esc(item.chunks)}</td>
      <td>${esc(clock(item.published_at))}</td>
      <td>${item.release_id === active.release_id ? badge('ok', '在线')
        : `<button class="btn sm danger" data-action="rollback" data-release="${esc(item.release_id)}">回退到此版本</button>`}</td>
    </tr>`).join('');

  const infoRows = info && !info.error ? [
    ['Collection', info.collection], ['向量', info.dimension ? `${info.dimension} 维 · ${info.metric}` : '—'],
    ['编码模型', info.model], ['最大 token', info.max_tokens_observed], ['Milvus', info.milvus_uri],
    ['语料版本', short(info.corpus_version, 16)], ['向量版本', short(info.embedding_version, 16)],
    ['本地文件', Object.entries(info.local_files || {}).map(([name, size]) => `${name} ${(size / 1024).toFixed(1)} KB`).join(' · ')],
  ] : [];

  return `<div class="page-head"><h2>发布</h2>
      <p class="muted">合并所有已批准的页面，生成候选版本，确认后发布。旧版本会保留，可以随时回退。</p></div>
    ${configNotice()}
    <div class="grid-2">
      <section class="card">
        <h3><span class="step-num sm">1</span> 合并已批准页面</h3>
        <p class="small">${approved.length} 个页面已全部批准${ready.length ? `，其中 <b>${ready.length}</b> 个还未上线` : '，都已上线'}。</p>
        ${ready.length ? `<details><summary>未上线的页面</summary><ul class="plain-list">${ready.map((item) =>
          `<li>${esc(pageLabel(item))}</li>`).join('')}</ul></details>` : ''}
        <div class="row">
          <button class="btn ${ready.length ? 'primary' : ''}" data-action="preview" ${approved.length && !running('preview') ? '' : 'disabled'}>
            ${running('preview') ? '合并中…' : '生成合并候选'}</button>
        </div>
        <h3 class="gap"><span class="step-num sm">2</span> 发布候选</h3>
        ${candidates ? `<ul class="plain-list">${candidates}</ul>` : '<div class="empty small">还没有合并候选。</div>'}
      </section>
      <section class="card">
        <h3>${configName()}在线版本</h3>
        ${active.error ? `<p class="field-error">${esc(active.error)}</p>` : `
          <div class="stats">
            <div><span class="num">${active.chunks ?? '—'}</span><span class="muted small">块</span></div>
            <div><span class="num">${chapters.length}</span><span class="muted small">章节</span></div>
            <div><span class="num small-num">${esc(clock(activeRelease?.published_at))}</span><span class="muted small">发布时间</span></div>
          </div>
          <p class="muted small">版本 <span class="mono" title="${esc(active.release_id)}">${esc(short(active.release_id, 16))}</span></p>
          <details><summary>章节分布</summary><div class="chip-cloud">${chapters
            .sort((a, b) => b[1] - a[1]).map(([name, num]) => badge('', `${name} ${num}`)).join(' ')}</div></details>`}
        <details data-action-open="load-index"><summary>索引详情与向量检查</summary>
          ${info?.error ? `<p class="field-error">${esc(info.error)}</p>`
            : infoRows.length ? `<dl>${infoRows.map(([k, v]) => `<dt>${esc(k)}</dt><dd class="mono">${esc(v ?? '—')}</dd>`).join('')}</dl>`
            : '<p class="muted small">加载中…</p>'}
          <div class="row">
            <button class="btn sm" data-action="refresh-index">刷新</button>
            <button class="btn sm" data-action="check-vectors" ${vector?.loading ? 'disabled' : ''}>${vector?.loading ? '检查中…' : '检查向量完整性'}</button>
          </div>
          ${!vector || vector.loading ? '' : vector.error ? `<p class="field-error">${esc(vector.error)}</p>`
            : `<p class="small">${vector.ok ? badge('ok', '向量完整') : badge('err', '向量异常')}
               ${vector.vectors} / ${vector.chunks} 个向量 · 维度 ${esc((vector.dimensions || []).join(', '))}</p>`}
        </details>
      </section>
    </div>
    <section class="card">
      <h3>历史版本</h3>
      <div class="table-wrap"><table>
        <thead><tr><th>版本</th><th>块数</th><th>发布时间</th><th></th></tr></thead>
        <tbody>${history || '<tr><td colspan="4" class="empty">无</td></tr>'}</tbody>
      </table></div>
    </section>`;
}

/* ---------- 检索 ---------- */

const RANK_LABELS = { bm25: '关键词', dense: '向量', sparse: '稀疏' };

function searchView() {
  const result = state.search;
  let body = '<div class="empty">输入一个问题，检查新内容能否被召回。</div>';
  if (state.searching) body = '<div class="empty">检索中…</div>';
  else if (result?.error) body = `<div class="empty field-error">${esc(result.error)}</div>`;
  else if (result) {
    body = (result.results || []).map((item, i) => `<article class="result">
        <div class="row wrap tight">
          <span class="rank">#${i + 1}</span>
          ${item.chapter ? badge('info', item.chapter) : ''}
          ${item.kind ? badge('', kindLabel(item.kind)) : ''}
          ${Object.entries(item.ranks || {}).map(([route, rank]) =>
            `<span class="muted small">${esc(RANK_LABELS[route] || route)} 第 ${esc(rank)}</span>`).join(' · ')}
          <span class="spacer"></span>
          ${item.source_url ? `<a class="small" href="${esc(sourceLink(item.source_url, item.source_anchor, item.source_text))}" target="_blank" rel="noreferrer">原文定位</a>` : ''}
        </div>
        <div class="content">${esc(item.content)}</div>
        ${item.asset_id ? `<img class="thumb" src="/api/asset?id=${encodeURIComponent(item.asset_id)}" alt="命中图片" loading="lazy">` : ''}
        <div class="muted small mono">${esc(item.chunk_id)} · rrf ${(item.rrf_score ?? 0).toFixed(4)}</div>
      </article>`).join('') || '<div class="empty">没有命中。可以换个说法，或检查对应页面是否已上线。</div>';
  }
  const meta = result && !result.error && !state.searching
    ? `<p class="muted small">${(result.results || []).length} 条 · 路由 ${esc((result.routes || []).join(' + ') || '—')}
       ${result.degraded ? badge('warn', '已降级') : ''}
       ${result.warnings?.length ? `· ${esc(result.warnings.join('；'))}` : ''}</p>` : '';
  return `<div class="page-head"><h2>检索</h2>
      <p class="muted">直接查询${configName()}的在线版本（关键词 + 向量双路召回后融合排序）。</p></div>
    <form class="search-bar" data-form="search">
      <input type="search" id="search-q" data-bind="searchQuery" placeholder="输入问题，例如：如何获取设备 Token" value="${esc(state.searchQuery)}">
      <input type="text" id="search-chapter" data-bind="searchChapter" placeholder="限定章节或小节（可选）" value="${esc(state.searchChapter)}">
      <select data-bind="searchLimit">${['3', '5', '10'].map((value) =>
        `<option value="${value}" ${state.searchLimit === value ? 'selected' : ''}>${value} 条</option>`).join('')}</select>
      <button class="btn primary" type="submit" ${state.searching ? 'disabled' : ''}>检索</button>
    </form>
    ${meta}
    <section class="card results">${body}</section>`;
}

const VIEWS = { overview: overviewView, collect: collectView, review: reviewView,
                publish: publishView, search: searchView };

/* ---------- 渲染 ---------- */

function captureUi() {
  const active = document.activeElement;
  const snap = { view: state.renderedView, scroll: window.scrollY, panes: {} };
  if (active && active.id && document.getElementById('main').contains(active)) {
    snap.focus = active.id;
    try { snap.start = active.selectionStart; snap.end = active.selectionEnd; } catch { /* 部分输入类型不支持 */ }
    snap.innerScroll = active.scrollTop;
  }
  document.querySelectorAll('#main [data-keep-scroll][id]').forEach((node) => { snap.panes[node.id] = node.scrollTop; });
  document.querySelectorAll('#main details').forEach((node, i) => { snap.panes[`details-${i}`] = node.open; });
  return snap;
}

function restoreUi(snap) {
  if (snap.view !== state.view) return;
  Object.entries(snap.panes).forEach(([id, value]) => {
    if (id.startsWith('details-')) return;
    const node = document.getElementById(id);
    if (node) node.scrollTop = value;
  });
  document.querySelectorAll('#main details').forEach((node, i) => {
    if (snap.panes[`details-${i}`] !== undefined) node.open = snap.panes[`details-${i}`];
  });
  window.scrollTo(0, snap.scroll);
  if (snap.focus) {
    const node = document.getElementById(snap.focus);
    if (node) {
      node.focus({ preventScroll: true });
      try { if (snap.start != null) node.setSelectionRange(snap.start, snap.end); } catch { /* 忽略 */ }
      node.scrollTop = snap.innerScroll || 0;
    }
  }
}

function renderChrome() {
  document.querySelectorAll('#tabs button').forEach((button) => {
    button.classList.toggle('active', button.dataset.view === state.view);
  });
  const all = pages();
  const count = (status) => all.filter((item) => item.status === status).length;
  const setCount = (name, value) => {
    const node = document.querySelector(`[data-count="${name}"]`);
    if (node) node.textContent = value ? String(value) : '';
  };
  setCount('review', count('reviewing'));
  setCount('publish', count('ready'));
  document.body.classList.toggle('project-mode', state.config === 'project');

  const services = state.data?.services;
  if (services) {
    const containers = services.containers || [];
    const up = containers.filter((item) => item.status.startsWith('Up ') && !item.status.includes('unhealthy'));
    const dot = (ok, name, detail) => `<span class="svc ${ok ? 'ok' : 'bad'}" title="${esc(detail)}">${esc(name)}</span>`;
    document.getElementById('services').innerHTML = dot(services.bge.ok, '编码服务', services.bge.detail || '')
      + dot(services.milvus.ok, 'Milvus', services.milvus.detail || '')
      + (containers.length ? dot(up.length === containers.length, `容器 ${up.length}/${containers.length}`,
        containers.map((item) => `${item.name}: ${item.status}`).join('\n')) : '');
  }
}

function render() {
  const main = document.getElementById('main');
  if (!state.loaded) {
    main.innerHTML = state.loadError
      ? `<div class="empty field-error">无法连接控制台服务：${esc(state.loadError)}</div>`
      : '<div class="empty">加载中…</div>';
    return;
  }
  const snap = captureUi();
  main.innerHTML = VIEWS[state.view]();
  restoreUi(snap);
  state.renderedView = state.view;
  renderChrome();
  renderDock();
  state.pendingRender = false;
}

function requestRender() {
  if (state.composing) state.pendingRender = true;
  else render();
}

let liveTimer = null;
function renderSoon() {
  clearTimeout(liveTimer);
  liveTimer = setTimeout(requestRender, 150);
}

/* ---------- 任务栏 ---------- */

const JOB_TONE = { running: 'info', done: 'ok', failed: 'err' };
const JOB_LABEL = { running: '运行中', done: '完成', failed: '失败' };

function renderDock() {
  const dock = document.getElementById('dock');
  const running = state.jobs.filter((job) => job.status === 'running').length;
  const failed = state.jobs.filter((job) => job.status === 'failed').length;
  const toggle = `<button class="dock-toggle ${running ? 'busy' : ''}" data-action="toggle-dock">
      ${running ? '<span class="spinner"></span>' : ''}后台任务${running ? ` · ${running} 运行中` : ''}${!running && failed ? ` · ${failed} 失败` : ''}
      <span class="muted">${state.dockOpen ? '▾' : '▴'}</span></button>`;
  if (!state.dockOpen) {
    dock.innerHTML = toggle;
    return;
  }
  const current = state.jobs.find((job) => job.id === state.selectedJob) || state.jobs[0];
  const list = state.jobs.slice(0, 30).map((job) => `<button class="list-item ${job.id === current?.id ? 'active' : ''}"
      data-action="select-job" data-id="${esc(job.id)}">
      <span class="dot ${JOB_TONE[job.status] || ''}"></span>
      <span class="grow"><span class="title">${esc(job.name)}</span>
        <span class="meta">${esc(ago(job.started_at))}${job.returncode == null ? '' : ` · 退出码 ${job.returncode}`}</span></span>
      ${badge(JOB_TONE[job.status] || '', JOB_LABEL[job.status] || job.status)}
    </button>`).join('');
  const previousLog = document.getElementById('job-log');
  const stick = !previousLog || previousLog.scrollTop + previousLog.clientHeight >= previousLog.scrollHeight - 20;
  const previousTop = previousLog?.scrollTop || 0;
  dock.innerHTML = `${toggle}<div class="dock-panel">
      ${state.jobs.length ? `<div class="dock-list">${list}</div>
        <div class="dock-log">
          <div class="muted small mono trunc" title="${esc(current?.argv)}">${esc(current?.argv)}</div>
          <pre id="job-log">${esc(state.jobDetail?.id === current?.id ? state.jobDetail.log : '（加载中…）')}</pre>
        </div>` : '<div class="empty small">还没有后台任务。</div>'}
    </div>`;
  const log = document.getElementById('job-log');
  if (log) log.scrollTop = stick ? log.scrollHeight : previousTop;
}

async function loadJobDetail() {
  if (!state.dockOpen || !state.jobs.length) return;
  const current = state.jobs.find((job) => job.id === state.selectedJob) || state.jobs[0];
  state.selectedJob = current.id;
  try {
    state.jobDetail = await getJSON(`/api/jobs/${current.id}`);
  } catch { /* 任务可能在服务重启后丢失 */ }
  renderDock();
}

function openDock(jobId) {
  state.dockOpen = true;
  if (jobId) state.selectedJob = jobId;
  renderDock();
  loadJobDetail();
}

/* ---------- 数据加载 ---------- */

let previousJobs = new Map();

function noticeJobChanges(jobs) {
  jobs.forEach((job) => {
    const before = previousJobs.get(job.id);
    if (before === 'running' && job.status !== 'running') {
      if (job.status === 'done') toast('ok', `${job.name}：完成`);
      else toast('err', `${job.name}：失败（退出码 ${job.returncode}）`, { action: 'open-job', id: job.id, label: '查看日志' });
    }
  });
  previousJobs = new Map(jobs.map((job) => [job.id, job.status]));
}

async function loadChunks() {
  if (!state.review) { state.chunks = null; return; }
  try {
    state.chunks = await getJSON(`/api/chunks?review=${encodeURIComponent(state.review)}`);
  } catch (error) {
    state.chunks = { review: state.review, chunks: [], warnings: [`读取失败：${error.message}`] };
  }
}

async function refresh() {
  const [data, reviews, quality] = await Promise.all([
    getJSON(withConfig('/api/state')),
    getJSON('/api/reviews'),
    getJSON('/api/quality').catch(() => state.quality),
  ]);
  state.data = data;
  state.reviews = reviews.reviews || [];
  state.quality = quality;
  state.jobs = data.jobs || [];
  noticeJobChanges(state.jobs);
  if (!state.reviews.some((item) => item.file === state.review)) {
    // 重新分块会生成新的候选文件；优先切到同一页面的新文件。
    const base = (file) => String(file || '').split('/').pop().split('.review')[0];
    const sameBase = state.reviews.find((item) => base(item.file) === base(state.review));
    const firstTodo = state.reviews.find((item) => item.approved < item.chunks) || state.reviews[0];
    state.review = (sameBase || firstTodo)?.file || null;
  }
  if (state.view === 'review' || !state.chunks) await loadChunks();
  state.loaded = true;
  state.loadError = '';
  const { server_time: _ignored, services: _services, ...stable } = data;
  const key = JSON.stringify([stable, state.reviews, quality?.summary, state.chunks]);
  if (key !== state.dataKey) {
    state.dataKey = key;
    requestRender();
  } else {
    renderChrome();
  }
  if (state.dockOpen) loadJobDetail();
}

async function loadIndexInfo() {
  try {
    state.indexInfo = await getJSON(withConfig('/api/index'));
  } catch (error) {
    state.indexInfo = { error: error.message };
  }
  requestRender();
}

/* ---------- 动作 ---------- */

let modalCtx = null;

function ask({ title, text, require = '', placeholder = '' }) {
  return new Promise((resolve) => {
    const input = document.getElementById('modal-input');
    document.getElementById('modal-title').textContent = title;
    document.getElementById('modal-text').textContent = text;
    document.getElementById('modal-error').classList.add('hidden');
    input.hidden = !require;
    input.value = '';
    input.placeholder = placeholder || require;
    document.getElementById('modal').classList.remove('hidden');
    modalCtx = { resolve, require };
    (require ? input : document.querySelector('[data-action="modal-confirm"]')).focus();
  });
}

function closeModal(result) {
  document.getElementById('modal').classList.add('hidden');
  const ctx = modalCtx;
  modalCtx = null;
  ctx?.resolve(result);
}

function confirmModal() {
  if (!modalCtx) return;
  const input = document.getElementById('modal-input');
  if (modalCtx.require && input.value.trim() !== modalCtx.require) {
    const error = document.getElementById('modal-error');
    error.textContent = `请输入“${modalCtx.require}”以确认。`;
    error.classList.remove('hidden');
    input.focus();
    return;
  }
  closeModal(true);
}

async function startJob(payload, { open = false, message } = {}) {
  const job = await postJSON('/api/jobs', { ...payload, config: state.config });
  previousJobs.set(job.id, 'running');
  state.jobs = [job, ...state.jobs.filter((item) => item.id !== job.id)];
  if (open) openDock(job.id);
  else toast('info', message || `已开始：${job.name}`, { action: 'open-job', id: job.id, label: '日志' });
  renderDock();
  return job;
}

function setView(view) {
  if (view === 'overview-must') {
    state.pageFilter = 'must';
    view = 'overview';
  }
  if (!VIEW_NAMES.includes(view)) return;
  state.view = view;
  if (location.hash.slice(1) !== view) history.replaceState(null, '', `#${view}`);
  window.scrollTo(0, 0);
  render();
  if (view === 'review' && state.chunks?.review !== state.review) loadChunks().then(requestRender);
}

async function openReview(file) {
  if (!file) return;
  const changed = file !== state.review;
  state.review = file;
  store.set('review', file);
  if (changed) {
    state.selectedChunk = null;
    state.editing = null;
    state.evidence = '';
    state.chunkFilter = 'all';
    state.chunkQuery = '';
    const list = document.getElementById('chunk-list');
    if (list) list.scrollTop = 0;
  }
  state.view = 'review';
  history.replaceState(null, '', '#review');
  render();
  await loadChunks();
  render();
  const detail = document.getElementById('chunk-detail');
  if (detail && changed) detail.scrollTop = 0;
}

function stepChunk(delta) {
  const visible = visibleChunks();
  if (!visible.length) return;
  const currentIndex = visible.findIndex((item) => item.chunk_id === state.selectedChunk);
  const base = currentIndex < 0 ? 0 : currentIndex;
  const next = Math.min(visible.length - 1, Math.max(0, base + delta));
  selectChunk(visible[next].chunk_id);
}

function selectChunk(id) {
  if (state.editing && state.editing.chunkId !== id) state.editing = null;
  state.selectedChunk = id;
  render();
  document.querySelector('#chunk-list .list-item.active')?.scrollIntoView({ block: 'nearest' });
  const detail = document.getElementById('chunk-detail');
  if (detail) detail.scrollTop = 0;
}

function setBound(key, value) {
  if (key.startsWith('editing.')) {
    if (state.editing) state.editing[key.slice(8)] = value;
  } else {
    state[key] = value;
  }
}

const ACTIONS = {
  goto: (t) => setView(t.dataset.view),
  set: (t) => { state[t.dataset.key] = t.dataset.value; render(); },
  'open-review': (t) => openReview(t.dataset.file),
  'select-chunk': (t) => selectChunk(t.dataset.id),
  'chunk-step': (t) => stepChunk(Number(t.dataset.step || 0)),
  'reset-chunk-filter': () => { state.chunkFilter = 'all'; state.chunkQuery = ''; render(); },
  'toggle-seen': (t) => {
    const chunk = (state.chunks?.chunks || []).find((item) => item.chunk_id === t.dataset.id);
    if (!chunk) return;
    const key = seenKey(chunk);
    if (state.seen[key]) delete state.seen[key];
    else state.seen[key] = true;
    store.set('seen', state.seen);
    render();
  },
  'reuse-evidence': () => {
    state.evidence = state.lastEvidence;
    render();
    document.getElementById('approval-evidence')?.focus();
  },
  'edit-chunk': (t) => {
    const chunk = (state.chunks?.chunks || []).find((item) => item.chunk_id === t.dataset.id);
    if (!chunk) return;
    state.editing = { chunkId: chunk.chunk_id, content: chunk.content || '',
                      aliases: (chunk.aliases || []).join('\n'), note: '', error: '', saving: false };
    render();
    document.getElementById('edit-content')?.focus();
  },
  'edit-cancel': () => { state.editing = null; render(); },
  'edit-save': async () => {
    const editing = state.editing;
    if (!editing) return;
    if (!editing.content.trim()) { editing.error = '正文不能为空。'; render(); return; }
    if (/\n\s*\n/.test(editing.content.trim())) { editing.error = '正文中不能有空行，请用单个换行分隔。'; render(); return; }
    editing.saving = true;
    editing.error = '';
    render();
    try {
      await startJob({ command: 'edit', review: state.chunks.review, chunk_id: editing.chunkId,
                       content: editing.content, aliases: lines(editing.aliases), note: editing.note.trim() },
      { message: '修正已提交，完成后该块会回到待批准' });
      state.editing = null;
    } catch (error) {
      editing.saving = false;
      editing.error = `提交失败：${error.message}`;
    }
    render();
  },
  reclean: async (t) => {
    if (!t.dataset.dir) return;
    await startJob({ command: 'clean', snapshot: `snapshots/${t.dataset.dir}` }, { message: '已开始重新分块，完成后会生成新的待核验版本' });
  },
  discover: async () => {
    const seed = lines(state.linksText)[0] || state.captureUrl.trim();
    if (!seed) throw new Error('请先在文本框里粘贴一个目录页链接。');
    state.linksBusy = true;
    state.linksMessage = '';
    render();
    try {
      const query = new URLSearchParams({ url: seed });
      if (state.linksPrefix.trim()) query.set('prefix', state.linksPrefix.trim());
      const found = await getJSON(`/api/links?${query}`);
      const existing = lines(state.linksText);
      const added = found.links.map((item) => item.url).filter((url) => !existing.includes(url));
      state.linksText = [...existing, ...added].join('\n');
      state.linksMessage = `在 ${found.prefix} 下找到 ${found.links.length} 个链接，新增 ${added.length} 个。`;
    } finally {
      state.linksBusy = false;
      render();
    }
  },
  batch: async () => {
    const urls = lines(state.linksText);
    if (!urls.length) throw new Error('请先粘贴要采集的链接。');
    await startJob({ command: 'batch', urls }, { open: true });
  },
  'clear-links': () => { state.linksText = ''; state.linksMessage = ''; render(); },
  preview: async () => {
    const approved = approvedReviews();
    if (!approved.length) throw new Error('还没有全部批准的页面。');
    await startJob({ command: 'preview', reviews: approved.map((item) => item.file), merged: 'merged/corpus.review.md' },
      { message: `正在合并 ${approved.length} 个页面，完成后候选会出现在下方` });
  },
  publish: async (t) => {
    const danger = state.config === 'project';
    const require = danger ? '发布到正式库' : '发布';
    const ok = await ask({
      title: danger ? '发布到正式库' : '发布到沙箱',
      text: `将构建索引并把${configName()}的在线版本切换到这个候选（${t.dataset.merged}）。旧版本保留，可回退。输入“${require}”确认。`,
      require,
    });
    if (ok) await startJob({ command: 'publish', merged: t.dataset.merged, confirm: true }, { open: true });
  },
  rollback: async (t) => {
    const releaseId = t.dataset.release;
    const ok = await ask({
      title: `回退${configName()}版本`,
      text: `把${configName()}的在线版本切换回 ${short(releaseId, 16)}。输入该版本 ID 的前 8 位确认。`,
      require: releaseId.slice(0, 8),
    });
    if (ok) await startJob({ command: 'rollback', release_id: releaseId, confirm: true }, { open: true });
  },
  'refresh-index': () => loadIndexInfo(),
  'check-vectors': async () => {
    state.vectorInfo = { loading: true };
    render();
    try {
      state.vectorInfo = await getJSON(withConfig('/api/index/vectors'));
    } catch (error) {
      state.vectorInfo = { error: error.message };
    }
    render();
  },
  'toggle-dock': () => { state.dockOpen = !state.dockOpen; renderDock(); loadJobDetail(); },
  'open-dock': () => openDock(),
  'open-job': (t) => openDock(t.dataset.id),
  'select-job': (t) => { state.selectedJob = t.dataset.id; state.jobDetail = null; renderDock(); loadJobDetail(); },
  'dismiss-toast': (t) => t.closest('.toast')?.remove(),
  'open-help': () => document.getElementById('help-modal').classList.remove('hidden'),
  'close-help': () => document.getElementById('help-modal').classList.add('hidden'),
  'modal-cancel': () => closeModal(false),
  'modal-confirm': () => confirmModal(),
};

const FORMS = {
  capture: async () => {
    const url = state.captureUrl.trim();
    if (!/^https?:\/\//i.test(url)) throw new Error('请输入 http:// 或 https:// 开头的网址。');
    await startJob({ command: 'run', url }, { open: true });
  },
  approve: async () => {
    const evidence = state.evidence.trim();
    if (!evidence) {
      document.getElementById('approval-evidence')?.focus();
      throw new Error('请先填写批准依据：说明你核对了什么。');
    }
    state.lastEvidence = evidence;
    store.set('lastEvidence', evidence);
    await startJob({ command: 'approve', review: state.chunks.review, evidence },
      { message: `正在批准「${pageTitle(state.chunks)}」` });
    render();
  },
  search: async () => {
    const q = state.searchQuery.trim();
    if (!q) return;
    state.searching = true;
    render();
    try {
      const query = new URLSearchParams({ q, limit: state.searchLimit, config: state.config });
      if (state.searchChapter.trim()) query.set('chapter', state.searchChapter.trim());
      state.search = await getJSON(`/api/search?${query}`);
    } catch (error) {
      state.search = { error: error.message };
    }
    state.searching = false;
    render();
  },
};

/* ---------- 事件 ---------- */

document.addEventListener('click', async (event) => {
  const target = event.target.closest('[data-action]');
  if (!target) {
    if (event.target.id === 'help-modal') ACTIONS['close-help']();
    return;
  }
  const handler = ACTIONS[target.dataset.action];
  if (!handler) return;
  event.preventDefault();
  try {
    await handler(target);
  } catch (error) {
    toast('err', error.message);
  }
});

document.getElementById('tabs').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-view]');
  if (button) setView(button.dataset.view);
});

document.addEventListener('submit', async (event) => {
  const name = event.target.dataset.form;
  if (!FORMS[name]) return;
  event.preventDefault();
  try {
    await FORMS[name]();
  } catch (error) {
    toast('err', error.message);
  }
});

function handleInput(target) {
  const key = target.dataset.bind;
  if (!key) return;
  setBound(key, target.value);
  if (target.id === 'links-text') {
    const count = lines(state.linksText).length;
    const batch = document.querySelector('[data-action="batch"]');
    if (batch) { batch.textContent = `采集 ${count} 个链接`; batch.disabled = !count || state.linksBusy; }
    const clear = document.querySelector('[data-action="clear-links"]');
    if (clear) clear.disabled = !count;
  }
  if (target.hasAttribute('data-live')) renderSoon();
}

document.addEventListener('input', (event) => {
  if (event.isComposing || state.composing) return;
  handleInput(event.target);
});
document.addEventListener('compositionstart', () => { state.composing = true; });
document.addEventListener('compositionend', (event) => {
  state.composing = false;
  handleInput(event.target);
  if (state.pendingRender) renderSoon();
});

document.addEventListener('change', (event) => {
  const target = event.target;
  if (target.id === 'config-select') {
    state.config = target.value;
    state.indexInfo = null;
    state.vectorInfo = null;
    state.search = null;
    state.dataKey = '';
    toast(state.config === 'project' ? 'err' : 'info', `目标库已切换为${configName()}`);
    refresh().catch((error) => toast('err', error.message));
    if (state.view === 'publish') loadIndexInfo();
    return;
  }
  if (target.tagName === 'SELECT' && target.dataset.bind) {
    setBound(target.dataset.bind, target.value);
    render();
  }
});

document.addEventListener('toggle', (event) => {
  const node = event.target;
  if (node.matches?.('details[data-action-open="load-index"]') && node.open && !state.indexInfo) loadIndexInfo();
}, true);

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    if (modalCtx) { closeModal(false); return; }
    if (!document.getElementById('help-modal').classList.contains('hidden')) { ACTIONS['close-help'](); return; }
    if (state.editing) { state.editing = null; render(); return; }
    if (state.dockOpen) { state.dockOpen = false; renderDock(); }
    return;
  }
  if (event.key === 'Enter' && modalCtx && event.target.id === 'modal-input') {
    event.preventDefault();
    confirmModal();
    return;
  }
  if (state.view !== 'review' || state.editing || modalCtx) return;
  if (event.target.matches('input, textarea, select') || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.key === 'ArrowDown' || event.key === 'j' || event.key === 'J') {
    event.preventDefault();
    stepChunk(1);
  } else if (event.key === 'ArrowUp' || event.key === 'k' || event.key === 'K') {
    event.preventDefault();
    stepChunk(-1);
  }
});

window.addEventListener('hashchange', () => {
  const view = location.hash.slice(1);
  if (VIEW_NAMES.includes(view) && view !== state.view) setView(view);
});

/* ---------- 启动 ---------- */

render();
refresh().then(() => {
  if (state.view === 'publish') loadIndexInfo();
}).catch((error) => {
  state.loadError = error.message;
  render();
});
setInterval(() => {
  if (document.hidden) return;
  refresh().catch(() => { /* 下次轮询重试 */ });
}, POLL_MS);
