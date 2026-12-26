/* H11: Server-computed scoring, replay, forecast, and feedback display (zero client-side scoring math) */

import { el, fmtNum, tagEl } from './api.js?v=10';

/**
 * Format server-computed scoring/prediction/feedback records into separate panels:
 * 1) 平台实分 (actual), 2) 历史回放 (replay), 3) 事前预测 (forecast), 4) 增分复核 (feedback).
 * Never recomputes scoring formulas on the client.
 */
export function buildServerScoringView(item) {
  const wrap = el('div', 'stack-list');
  const res = item?.result && typeof item.result === 'object' ? item.result : {};
  const sum = item?.summary && typeof item.summary === 'object' ? item.summary : {};

  // Separate actual vs replay vs forecast vs feedback badges
  const kindLabelMap = {
    actual: ['平台实分', 'c-green'],
    replay: ['历史回放', 'c-blue'],
    forecast: ['事前预测', 'c-purple'],
    feedback: ['增分复核', 'c-orange'],
    calculation: ['服务端复算', 'c-blue'],
    prediction: ['冻结预测', 'c-purple'],
    snapshot: ['平台快照', 'c-green'],
  };
  const tagKey = res.kind || item?.kind || 'calculation';
  const [lbl, cls] = kindLabelMap[tagKey] || [String(tagKey), 'c-muted'];

  const headBox = el('div', 'soft-box');
  const top = el('div', 'row-between');
  top.appendChild(el('b', '', '服务端计分与估分结果（严禁前端重算）'));
  top.appendChild(tagEl(lbl, cls));
  headBox.appendChild(top);

  const metrics = [];
  if (res.actual_score !== undefined && res.actual_score !== null) {
    metrics.push(`平台实分 ${fmtNum(res.actual_score, 3)}`);
  }
  if (res.score_estimate !== undefined && res.score_estimate !== null) {
    metrics.push(`预测分 ${fmtNum(res.score_estimate, 3)}`);
  }
  if (res.delta_estimate !== undefined && res.delta_estimate !== null) {
    const d = Number(res.delta_estimate);
    metrics.push(`预测增分 ${d >= 0 ? '+' : ''}${fmtNum(d, 3)}`);
  }
  if (res.actual_delta !== undefined && res.actual_delta !== null) {
    const a = Number(res.actual_delta);
    metrics.push(`实际增分 ${a >= 0 ? '+' : ''}${fmtNum(a, 3)}`);
  }
  if (res.delta_error !== undefined && res.delta_error !== null) {
    const e = Number(res.delta_error);
    metrics.push(`增分误差 ${e >= 0 ? '+' : ''}${fmtNum(e, 3)}`);
  }
  if (res.public_contribution !== undefined && res.public_contribution !== null) {
    metrics.push(`公开贡献 ${fmtNum(res.public_contribution, 4)}`);
  }
  if (res.hidden_remainder !== undefined && res.hidden_remainder !== null) {
    metrics.push(`隐藏余差 ${fmtNum(res.hidden_remainder, 4)}`);
  }
  // Keep a server-supplied null for zero actual gain, even on legacy records.
  const recovery = Object.hasOwn(res, 'recovery_pct') ? res.recovery_pct : res.recovery_rate;
  if (recovery === null && res.actual_delta === 0) {
    metrics.push('还原率：未定义（实增为零）');
  } else if (recovery !== undefined && recovery !== null) {
    metrics.push(`还原率 ${fmtNum(recovery, 1)}%`);
  }
  if (res.direction_match === true) metrics.push('方向命中：是');
  if (res.direction_match === false) metrics.push('方向命中：否（反向）');

  if (metrics.length) {
    headBox.appendChild(el('span', 'lbl mono', metrics.join(' · ')));
  } else {
    headBox.appendChild(el('span', 'lbl', '无服务端计算数值或等待补齐依赖。'));
  }

  if (Array.isArray(res.missing) && res.missing.length) {
    headBox.appendChild(
      el('span', 'lbl', `缺项/受阻原因：${res.missing.join('、')}`),
    );
  }
  if (sum.missing_reason) {
    headBox.appendChild(el('span', 'lbl', `缺口说明：${sum.missing_reason}`));
  }
  const level = res.level ?? res.model_level;
  if (res.rule_id || res.model_version || level) {
    headBox.appendChild(
      el(
        'span',
        'lbl mono',
        [
          res.rule_id ? `规则 ${res.rule_id}` : null,
          res.model_version ? `模型 ${res.model_version}` : null,
          level ? `能力 ${level}` : null,
        ]
          .filter(Boolean)
          .join(' · '),
      ),
    );
  }
  wrap.appendChild(headBox);
  return wrap;
}
