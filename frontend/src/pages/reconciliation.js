import {heading, panel} from '../components/common/heading.js';
import {entries, records} from '../components/common/records.js';
import {badge} from '../components/common/status.js';
import {topic} from '../constants/project.js';
import {date, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

const statusBadge = value => badge(value);

export function reconciliationPage(state, identity) {
  const list = state.reconciliations || [];
  const selected = list.find(row => row.id === identity) || list[0];
  const operator = state.session.role === 'operator';
  const rows = list.map(row => [
    `<a href="#reconciliation/${row.id}" ${row.id === selected?.id ? 'aria-current="true"' : ''}>${esc(row.title)}</a>`,
    statusBadge(row.status), esc(`${row.verified_segments + row.skipped_segments}/${row.total_segments}`),
    esc(String(row.total_differences)), esc(date(row.updated_at)),
  ]);

  const form = operator ? `
    <form id="recon-form" class="brief">
      <h2>新建月底盘点对账</h2>
      <label><span>旧批（对账基准）</span><select name="base_case_id" required>${caseOptions(state.cases)}</select></label>
      <label><span>新批（月底盘点）</span><select name="target_case_id" required>${caseOptions(state.cases)}</select></label>
      <label><span>号段宽度（每个号段覆盖的编号数）</span><input name="segment_width" type="number" min="1" max="10000" value="100" required></label>
      <label><span>每轮核对号段数（留空则一次核完，中断后可按号段恢复）</span><input name="segment_budget" type="number" min="1" max="10000" placeholder="留空"></label>
      <div class="actions form-actions"><button>创建并开始对账</button></div>
    </form>` : '';

  return `${heading(topic.modules[4], '任选两批已巡检目录，按号段核对新登、下架、谱名或份数变化；内容一致的号段跳过且不读谱名原文。')}
    <div class="spread">
      <section aria-label="对账任务">${records(['对账任务', '状态', '号段进度', '差异条数', '更新时间'], rows, '尚无对账任务。经办员可以从右侧选择两批目录发起。')}</section>
      <aside>${form || '<p class="note">仅经办员可发起对账。</p>'}</aside>
    </div>
    ${selected ? detailPanel(state, selected, operator) : ''}`;
}

function caseOptions(cases) {
  return cases.map(row => `<option value="${row.id}">#${row.id} ${esc(row.title)}</option>`).join('');
}

function detailPanel(state, selected, operator) {
  const segments = selected.segments || [];
  const canRetry = operator && ['paused', 'failed'].includes(selected.status);
  const tools = canRetry ? `<button class="secondary" id="recon-retry" data-id="${selected.id}">从待核号段恢复</button>` : '';
  const progress = selected.total_segments
    ? `${selected.verified_segments + selected.skipped_segments}/${selected.total_segments}（已核实 ${selected.verified_segments} · 跳过 ${selected.skipped_segments} · 待核 ${selected.total_segments - selected.verified_segments - selected.skipped_segments}）`
    : '号段计划生成中';
  const segmentRows = [...segments]
    .sort((a, b) => (a.status === 'pending' ? 1 : 0) - (b.status === 'pending' ? 1 : 0))
    .map(segment => ({
      '号段': `${segment.range_start}–${segment.range_end}`,
      '核对状态': {pending: '待核', verified: '已核实', skipped: '已跳过'}[segment.status],
      '核对结果': {same: '一致', skipped: '内容一致已跳过', different: '存在差异'}[segment.result_kind] || '待核',
      '旧批叶页': (segment.base_pages || []).join('、'),
      '新批叶页': (segment.target_pages || []).join('、'),
      '差异条数': (segment.differences || []).length,
    }));
  const diffRows = segments.flatMap(segment => (segment.differences || []).map(diff => ({
    '号段': `${segment.range_start}–${segment.range_end}`, ...diff,
  })));
  const skipRows = segments.filter(s => s.status === 'skipped').map(segment => ({
    '号段': `${segment.range_start}–${segment.range_end}`,
    '内容指纹': segment.base_digest,
    '旧批叶页': (segment.base_pages || []).join('、'),
    '新批叶页': (segment.target_pages || []).join('、'),
    '跳过原因': JSON.stringify(segment.base_pages) !== JSON.stringify(segment.target_pages)
      ? '页边界不同但内容一致，按口径跳过且不读取谱名原文' : '两批内容一致，直接跳过',
  }));
  const backfills = selected.backfill_runs || [];

  return `<section class="panel">
      <h2>${esc(selected.title)} ${statusBadge(selected.status)}</h2>
      <p class="note">号段进度：${esc(progress)}　差异总数：${selected.total_differences}${tools ? `　${tools}` : ''}</p>
      ${selected.error ? `<p class="error">${esc(selected.error)}</p>` : ''}
      ${selected.report ? `<p>${esc(selected.report.summary)}</p>` : ''}
    </section>
    ${selected.report ? reportPanels(selected.report) : ''}
    ${panel('号段核对结果（已核实优先，待核置后）', segmentRows.length ? entries(segmentRows) : '<p class="empty">号段计划生成中。</p>')}
    ${panel('差异明细（重试不会重复记录已记下的差异）', diffRows.length ? entries(diffRows) : '<p class="empty">暂无差异。</p>')}
    ${panel('跳过号段（不读谱名原文）', skipRows.length ? entries(skipRows) : '<p class="empty">暂无跳过号段。</p>')}
    ${panel('补做核对材料', backfills.length ? entries(backfills) : '<p class="empty">两批巡检材料齐全，未触发补做。</p>')}`;
}

function reportPanels(report) {
  const metrics = Object.entries(report.metrics)
    .map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');
  const source = report.sections.find(section => section.title === '两批来源');
  return `<div class="spread evidence-top"><dl class="metrics">${metrics}</dl>
    <aside class="brief"><h2>两批来源及核对结果</h2>${source ? entries(source.rows) : ''}</aside></div>`;
}

export function bindReconciliation(state, api, fail, refresh) {
  submit('recon-form', async data => {
    const payload = {
      base_case_id: Number(data.get('base_case_id')),
      target_case_id: Number(data.get('target_case_id')),
      segment_width: Number(data.get('segment_width')),
    };
    const budget = data.get('segment_budget');
    if (budget) payload.segment_budget = Number(budget);
    const created = await api('/reconciliations', {method: 'POST', data: payload});
    window.location.hash = `reconciliation/${created.id}`;
    setTimeout(refresh, 400);
  }, fail);
  const retry = document.getElementById('recon-retry');
  retry?.addEventListener('click', async () => {
    try {
      await api(`/reconciliations/${retry.dataset.id}/retry`, {method: 'POST'});
      setTimeout(refresh, 400);
    } catch (error) { fail(error); }
  });
}
