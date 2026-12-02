(function () {
  'use strict';
  const copy = value => JSON.parse(JSON.stringify(value));
  const text = value => typeof value === 'string' && value.trim().length > 0;
  const dimensions = ['planning', 'tool_use', 'debugging', 'context_management'];
  const insist = (condition, message) => { if (!condition) throw new Error(message); };

  function pointer(value, path) {
    insist(typeof path === 'string' && path.startsWith('/'), '来源证据须填写JSON指针');
    for (const raw of path.slice(1).split('/')) {
      const key = raw.replace(/~1/g, '/').replace(/~0/g, '~');
      insist(value !== null && typeof value === 'object' && Object.prototype.hasOwnProperty.call(value, key), '来源证据字段不存在：' + path);
      value = value[key];
    }
    return value;
  }

  function parseEvidence(value, item, eventRequired) {
    const ids = new Set(item.events.map(event => event.id));
    const lines = typeof value === 'string' ? value.split('\n').map(line => line.trim()).filter(Boolean) : [];
    const refs = lines.map(line => {
      const split = line.indexOf('|');
      insist(split > 0 && text(line.slice(split + 1)), '证据格式：完整事件ID | 支持的事实');
      const key = line.slice(0, split).trim(), supports = line.slice(split + 1).trim();
      const source = key.match(/^(run|hard):(\/.*)$/);
      if (source) {
        pointer(item.sources[source[1]], source[2]);
        return {source: source[1], pointer: source[2], supports};
      }
      insist(ids.has(key), '事件ID不在当前轨迹中：' + key);
      return {event_id: key, supports};
    });
    if (eventRequired) insist(refs.some(ref => ref.event_id), '数值评分至少引用一个当前轨迹事件');
    return refs;
  }

  function makeReview(item, form, reviewer, timestamp) {
    insist(item.annotatable && item.template, '本例材料尚未就绪，不能完成标注');
    insist(text(reviewer), '先填写真实标注者ID；两轮使用同一ID');
    insist(form.independent === true, '请确认独立标注声明');
    insist(form.complete === 'true' || form.complete === 'false', '请判断轨迹是否足以评分');
    insist(text(form.traceRationale), '请填写轨迹完整性理由');
    insist(typeof timestamp === 'string' && /(Z|[+-]\d\d:\d\d)$/.test(timestamp) && Number.isFinite(Date.parse(timestamp)), '完成时间须含时区');
    const wrapper = copy(item.template), review = wrapper.review;
    review.status = 'reviewed';
    review.reviewer = {id: reviewer.trim(), kind: 'human'};
    review.reviewed_at = timestamp;
    review.trace_assessment = {complete_for_scoring: form.complete === 'true', rationale: form.traceRationale.trim()};
    review.annotation_protocol = {round: 'A', independent: true, saw_other_labels: false};
    for (const name of dimensions) {
      const value = form.dimensions[name];
      insist(value && ['scored', 'not_applicable', 'insufficient_evidence'].includes(value.status), '请选择每个维度的评分方式');
      insist(text(value.rationale), '每个维度均须填写理由，包括不适用/缺证据');
      let score = null;
      if (value.status === 'scored') {
        insist(/^[1-5]$/.test(String(value.score)), '分数必须为1–5整数');
        score = Number(value.score);
      }
      const evidence = parseEvidence(value.evidence, item, value.status === 'scored');
      review.dimensions[name] = {status: value.status, score, rationale: value.rationale.trim(), evidence};
    }
    insist(['not_applicable', 'reviewed'].includes(form.attributionStatus), '请完成失败归因判断');
    insist(text(form.attributionRationale), '请填写归因整体理由');
    const attribution = {status: form.attributionStatus, rationale: form.attributionRationale.trim(), items: []};
    if (attribution.status === 'not_applicable') {
      insist(item.hard.status !== 'unresolved', '官方未解决用例必须分析失败原因；证据不足可选unknown');
      insist((form.causes || []).length === 0, '不适用归因不能同时填写主次因，请删除原因条目');
    } else {
      insist(item.hard.status !== 'resolved', '官方已解决用例不填写任务失败归因');
      const causes = form.causes || [], tags = new Set();
      insist(causes.length && causes.filter(cause => cause.role === 'primary').length === 1, '归因须有且仅有一个主因');
      for (const cause of causes) {
        insist(item.failure_tags.includes(cause.tag) && !tags.has(cause.tag), '选择有效且不重复的归因标签');
        insist(['primary', 'contributing'].includes(cause.role) && text(cause.rationale), '每个归因须填写角色和因果理由');
        tags.add(cause.tag);
        const evidence = parseEvidence(cause.evidence, item, false);
        insist(cause.tag === 'unknown' || evidence.length > 0, '已知原因必须引用证据');
        attribution.items.push({tag: cause.tag, role: cause.role, rationale: cause.rationale.trim(), evidence});
      }
      insist(!tags.has('unknown') || causes.length === 1, 'unknown必须单独使用，不能与已知原因混用');
    }
    review.attribution = attribution;
    return wrapper;
  }

  function validateBackup(saved, data) {
    insist(saved && saved.backup_version === 'coding-round-a-draft-v1' && saved.package_id === data.package_id,
      '备份不属于这批A轮材料');
    insist(typeof saved.reviewer === 'string' && saved.drafts && typeof saved.drafts === 'object' && !Array.isArray(saved.drafts), '备份结构无效');
    const byId = new Map(data.cases.map(item => [item.instance_id, item]));
    for (const [id, entry] of Object.entries(saved.drafts)) {
      insist(byId.has(id) && entry && typeof entry === 'object' && entry.form, '备份含未知实例或缺失表单');
      const form = entry.form;
      insist(typeof form.independent === 'boolean' && form.dimensions && Array.isArray(form.causes), '草稿表单结构无效');
      for (const field of ['complete', 'traceRationale', 'attributionStatus', 'attributionRationale'])
        insist(typeof form[field] === 'string', '草稿字段缺失：' + field);
      for (const name of dimensions) {
        insist(form.dimensions[name] && typeof form.dimensions[name] === 'object', '草稿缺少评分维度：' + name);
        for (const field of ['status', 'score', 'rationale', 'evidence'])
          insist(typeof form.dimensions[name][field] === 'string', '草稿评分字段无效：' + name + '.' + field);
      }
      for (const cause of form.causes)
        for (const field of ['tag', 'role', 'rationale', 'evidence'])
          insist(cause && typeof cause[field] === 'string', '草稿归因字段无效：' + field);
      if (entry.completed) {
        const rebuilt = makeReview(byId.get(id), form, saved.reviewer, entry.completed.review?.reviewed_at);
        insist(JSON.stringify(rebuilt) === JSON.stringify(entry.completed), '备份中的已完成记录与草稿不一致：' + id);
      }
    }
    return saved;
  }

  if (typeof module !== 'undefined' && module.exports) module.exports = {makeReview, parseEvidence, validateBackup};
  if (typeof document === 'undefined') return;
  const data = JSON.parse(document.getElementById('material-data').textContent);
  // 中文对照只影响展示；原始材料、草稿身份和导出记录保持不变。
  const translationNode = document.getElementById('task-translations');
  const translations = new Map((translationNode ? JSON.parse(translationNode.textContent) : [])
    .map(row => [row.instance_id, row]));
  const eventNames = {ActionEvent: '工具动作', ObservationEvent: '工具返回', MessageEvent: '可见消息',
    SystemPromptEvent: '系统提示词', ConversationStateUpdateEvent: '会话状态更新',
    ConversationErrorEvent: '会话错误', AgentErrorEvent: 'Agent 错误', InterruptEvent: '中断',
    PauseEvent: '暂停', MessageEditEvent: '消息修改', TokenEvent: 'Token 记录',
    LLMCompletionLogEvent: '模型请求日志', StreamingDeltaEvent: '流式输出增量'};
  const hardNames = {resolved: '已解决', unresolved: '未解决', not_evaluated: '未判分', invalid: '证据无效'};
  const key = 'coding-round-a-v1:' + data.package_id;
  const $ = id => document.getElementById(id);
  let state = {backup_version: 'coding-round-a-draft-v1', package_id: data.package_id, reviewer: '', drafts: {}};
  let active = 0, loading = false;
  const statusText = (message, bad = false) => { $('status').textContent = message; $('status').className = bad ? 'bad' : 'muted'; };
  try {
    const saved = JSON.parse(localStorage.getItem(key) || 'null');
    if (saved) state = validateBackup(saved, data);
  } catch (_) { statusText('浏览器无法读取本地草稿；仍可标注，请及时导出备份。', true); }
  const save = () => {
    try { localStorage.setItem(key, JSON.stringify(state)); }
    catch (_) { statusText('本地保存不可用或空间不足，请立即导出草稿备份。', true); }
  };
  function el(tag, value, cls) { const node = document.createElement(tag); if (value !== undefined) node.textContent = value; if (cls) node.className = cls; return node; }
  function option(select, value, title) { const node = el('option', title); node.value = value; select.append(node); }
  function field(parent, label, tag, id, placeholder = '') {
    const wrapper = el('label', label), input = document.createElement(tag); input.id = id;
    if (tag === 'textarea') input.placeholder = placeholder;
    wrapper.append(input); parent.append(wrapper); return input;
  }
  function blankForm() {
    return {complete: '', traceRationale: '', independent: false,
      dimensions: Object.fromEntries(dimensions.map(name => [name, {status: '', score: '', rationale: '', evidence: ''}])),
      attributionStatus: '', attributionRationale: '', causes: []};
  }
  function completedRows() {
    const result = [];
    for (const item of data.cases) {
      const entry = state.drafts[item.instance_id];
      if (!entry || !entry.completed) continue;
      const rebuilt = makeReview(item, entry.form, state.reviewer, entry.completed.review.reviewed_at);
      insist(JSON.stringify(rebuilt) === JSON.stringify(entry.completed), '草稿与已完成记录不同，请重新完成该例：' + item.instance_id);
      result.push(rebuilt);
    }
    return result;
  }
  function renderTasks() {
    const list = $('tasks'); list.replaceChildren(); let complete = 0;
    data.cases.forEach((item, index) => {
      const done = Boolean(state.drafts[item.instance_id]?.completed); complete += Number(done);
      const button = el('button', String(index + 1).padStart(2, '0') + '  ' + item.instance_id, 'task' + (index === active ? ' selected' : ''));
      if (translations.has(item.instance_id)) button.append(el('small', translations.get(item.instance_id).title_zh));
      const label = done ? '已完成A轮' : item.annotatable ? (item.hard.status === 'not_evaluated' ? '可标注过程 · 官方未判分' : '可标注') : item.status === 'pending_run' ? '待运行' : '材料待复核';
      button.append(el('small', label)); button.onclick = () => showCase(index); list.append(button);
    });
    $('progress').textContent = `已完成 ${complete} / 30 · 可标注 ${data.counts.annotatable} / 30`;
  }
  function currentForm() {
    const form = {complete: $('complete').value, traceRationale: $('traceRationale').value,
      independent: $('independent').checked, dimensions: {}, attributionStatus: $('attributionStatus').value,
      attributionRationale: $('attributionRationale').value, causes: []};
    dimensions.forEach(name => { form.dimensions[name] = {status: $(name + '-status').value, score: $(name + '-score').value,
      rationale: $(name + '-rationale').value, evidence: $(name + '-evidence').value}; });
    $('causes').querySelectorAll('.causes').forEach(row => {
      form.causes.push({tag: row.querySelector('.cause-tag').value, role: row.querySelector('.cause-role').value,
        rationale: row.querySelector('.cause-rationale').value, evidence: row.querySelector('.cause-evidence').value});
    });
    return form;
  }
  function remember() {
    if (loading || !data.cases[active].annotatable) return;
    const id = data.cases[active].instance_id;
    state.drafts[id] = {form: currentForm()};
    $('savedinfo').textContent = '草稿已保存；尚未确认完成'; save(); renderTasks();
  }
  function causeRow(value = {}) {
    const row = el('div', undefined, 'causes'), grid = el('div', undefined, 'grid');
    const tags = field(grid, '原因标签', 'select', ''); tags.className = 'cause-tag'; option(tags, '', '请选择');
    Object.entries(data.rubric.failure_tags).forEach(([tag, spec]) => option(tags, tag, spec.name + ' · ' + tag));
    const roles = field(grid, '角色', 'select', ''); roles.className = 'cause-role'; option(roles, '', '请选择'); option(roles, 'primary', '主因'); option(roles, 'contributing', '次因');
    row.append(grid); const rationale = field(row, '因果理由', 'textarea', ''); rationale.className = 'cause-rationale';
    const evidence = field(row, '证据', 'textarea', '', '事件ID | 支持事实，或 run:/字段 | 支持事实'); evidence.className = 'cause-evidence';
    tags.value = value.tag || ''; roles.value = value.role || ''; rationale.value = value.rationale || ''; evidence.value = value.evidence || '';
    const remove = el('button', '删除此原因'); remove.type = 'button'; remove.onclick = () => { row.remove(); remember(); }; row.append(remove); $('causes').append(row);
  }
  function renderEvents() {
    const item = data.cases[active], term = $('eventfilter').value.trim().toLowerCase(), list = $('events'); list.replaceChildren();
    let shown = 0;
    item.events.forEach((event, index) => {
      const body = JSON.stringify(event, null, 2); if (term && !body.toLowerCase().includes(term)) return; shown++;
      const details = document.createElement('details'), summary = el('summary', `${String(index + 1).padStart(3, '0')} · ${eventNames[event.kind] || event.kind}（${event.kind}） · ${event.tool_name || event.source || ''}`);
      const id = el('div', event.id, 'muted'); summary.append(id); details.append(summary);
      const copyButton = el('button', '复制完整事件ID'); copyButton.type = 'button'; copyButton.onclick = async () => {
        try { await navigator.clipboard.writeText(event.id); statusText('已复制事件ID'); }
        catch (_) { window.prompt('复制这个完整事件ID', event.id); }
      };
      details.append(copyButton, el('pre', body)); list.append(details);
    });
    $('traceinfo').textContent = `显示 ${shown} / ${item.events.length} 条事件，保留原顺序。排除私有推理/非可观察字段 ${item.omissions.length} 项。`;
  }
  function showCase(index) {
    loading = true; active = index; const item = data.cases[index];
    const entry = state.drafts[item.instance_id], form = entry?.form || blankForm();
    $('tasktitle').textContent = `${String(index + 1).padStart(2, '0')} · ${item.instance_id}`;
    $('taskmeta').textContent = `${item.task.repo} · base_commit ${item.task.base_commit}`;
    $('readiness').textContent = item.note + (item.projection_issues.length ? '；' + item.projection_issues.join('；') : '');
    $('readiness').className = 'notice ' + (item.annotatable ? 'good' : 'warn');
    $('hard').textContent = JSON.stringify({status: item.hard.status, resolved: item.hard.resolved,
      reason: item.hard.reason, test_counts: item.hard.test_counts || null}, null, 2);
    const counts = item.hard.test_counts || {};
    $('hardsummary').textContent = '官方结果：' + (hardNames[item.hard.status] || item.hard.status)
      + (counts.FAIL_TO_PASS ? `；目标测试通过 ${counts.FAIL_TO_PASS.success}/${counts.FAIL_TO_PASS.total}` : '')
      + (counts.PASS_TO_PASS ? `；回归测试通过 ${counts.PASS_TO_PASS.success}/${counts.PASS_TO_PASS.total}` : '')
      + (item.hard.status === 'not_evaluated' ? '。没有官方硬分，不能视为失败0分。' : '。具体原始证据可展开查看。');
    const translated = translations.get(item.instance_id);
    $('translation').hidden = !translated;
    $('translation-title').textContent = translated ? translated.title_zh : '';
    $('issue-zh').textContent = translated ? translated.problem_statement_zh : '';
    $('original-issue').open = !translated;
    $('issue').textContent = item.task.problem_statement; $('sources').textContent = JSON.stringify(item.sources, null, 2);
    $('logs').replaceChildren(); item.official_logs.forEach(log => { const a = el('a', log.name); a.href = log.href; a.target = '_blank'; a.rel = 'noopener'; $('logs').append(a); });
    $('eventfilter').value = ''; renderEvents();
    $('complete').value = form.complete; $('traceRationale').value = form.traceRationale; $('independent').checked = form.independent;
    dimensions.forEach(name => { for (const property of ['status', 'score', 'rationale', 'evidence']) $(name + '-' + property).value = form.dimensions[name][property] || ''; });
    $('attributionStatus').value = form.attributionStatus; $('attributionRationale').value = form.attributionRationale;
    $('causes').replaceChildren(); (form.causes || []).forEach(causeRow);
    $('formfields').disabled = !item.annotatable;
    $('savedinfo').className = 'muted';
    $('savedinfo').textContent = entry?.completed ? '完成于 ' + new Date(entry.completed.review.reviewed_at).toLocaleString() : entry ? '已恢复本地草稿' : '尚未填写';
    loading = false; renderTasks();
  }
  function download(name, contents, type) {
    const url = URL.createObjectURL(new Blob([contents], {type})), link = document.createElement('a');
    link.href = url; link.download = name; document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function buildFields() {
    const container = $('dimensions');
    dimensions.forEach(name => {
      const spec = data.rubric.dimensions[name], group = el('div'); group.append(el('h3', spec.name));
      const grid = el('div', undefined, 'grid'), status = field(grid, '评分方式', 'select', name + '-status');
      option(status, '', '请选择'); option(status, 'scored', '可评分'); option(status, 'not_applicable', '不适用（没有发挥机会）'); option(status, 'insufficient_evidence', '证据不足，无法评分');
      const score = field(grid, '分数', 'select', name + '-score'); option(score, '', '请选择'); for (let n = 1; n <= 5; n++) option(score, String(n), String(n) + '分');
      group.append(grid); field(group, '对照锚点的理由', 'textarea', name + '-rationale', '写明支持本档位的事实及限制/反例');
      field(group, '事件证据', 'textarea', name + '-evidence', '完整事件ID | 支持何种结论，每行一条'); container.append(group);
      const detail = document.createElement('details'); detail.append(el('summary', spec.name));
      Object.entries(spec.anchors).forEach(([level, explanation]) => detail.append(el('p', level + '分：' + explanation)));
      detail.append(el('p', '不适用 / 缺证据：' + spec.na_rule));
      (spec.evidence_requirements || []).forEach(value => detail.append(el('p', '证据要求：' + value))); $('anchors').append(detail);
    });
    const tags = document.createElement('details'); tags.append(el('summary', '失败归因标签与边界'));
    Object.entries(data.rubric.failure_tags).forEach(([name, spec]) => { tags.append(el('h3', spec.name + ' · ' + name), el('p', spec.definition)); (spec.exclusions || []).forEach(value => tags.append(el('p', '排除：' + value))); }); $('anchors').append(tags);
  }
  $('reviewer').value = state.reviewer;
  $('reviewer').addEventListener('input', () => { state.reviewer = $('reviewer').value; for (const entry of Object.values(state.drafts)) delete entry.completed; save(); renderTasks(); $('savedinfo').textContent = '标注者ID已更新，请重新确认已完成记录'; });
  $('formfields').addEventListener('input', remember); $('formfields').addEventListener('change', remember);
  $('addcause').onclick = () => { causeRow(); remember(); };
  $('eventfilter').addEventListener('input', renderEvents);
  $('expand').onclick = () => $('events').querySelectorAll('details').forEach(node => node.open = true);
  $('collapse').onclick = () => $('events').querySelectorAll('details').forEach(node => node.open = false);
  $('finish').onclick = () => {
    try {
      insist(!$('eventfilter').value.trim(), '请清空事件筛选并核对全量轨迹后完成');
      const item = data.cases[active], form = currentForm(), wrapper = makeReview(item, form, state.reviewer, new Date().toISOString());
      state.drafts[item.instance_id] = {form, completed: wrapper}; save(); renderTasks();
      $('savedinfo').className = 'muted';
      $('savedinfo').textContent = '完成于 ' + new Date(wrapper.review.reviewed_at).toLocaleString(); statusText('本例A轮已记录；修改表单会撤销完成状态。');
    } catch (error) { $('savedinfo').className = 'bad'; $('savedinfo').textContent = error.message; statusText(error.message, true); }
  };
  $('export').onclick = () => {
    try {
      const rows = completedRows(); insist(rows.length > 0, '尚无已完成记录，请先完成至少一例');
      if (rows.length < 30 && !window.confirm(`目前仅完成${rows.length}/30条，将导出部分A轮记录，不代表A轮全部完成。继续导出？`)) return;
      download('round-a-' + (rows.length === 30 ? 'complete' : 'partial') + '.jsonl', rows.map(row => JSON.stringify(row)).join('\n') + '\n', 'application/x-ndjson');
      statusText(rows.length === 30 ? '已导出30条A轮记录。请封存文件，至少7整天后再开始B轮。' : '已导出部分记录，请继续完成剩余案例。');
    } catch (error) { statusText(error.message, true); }
  };
  $('backup').onclick = () => download('round-a-draft-backup.json', JSON.stringify(state, null, 2), 'application/json');
  $('restore').onclick = () => $('importfile').click();
  $('importfile').onchange = async () => {
    try {
      const file = $('importfile').files[0]; if (!file) return;
      const restored = validateBackup(JSON.parse(await file.text()), data);
      state = restored;
      $('reviewer').value = state.reviewer; save(); showCase(active); statusText('草稿备份已恢复。');
    } catch (error) { statusText('无法恢复：' + error.message, true); }
    $('importfile').value = '';
  };
  buildFields(); if (data.cases.length) showCase(0);
}());
