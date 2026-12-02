'use strict';

const API = location.protocol === 'file:' ? 'http://127.0.0.1:8001' : '';

const state = {
  token: localStorage.getItem('dp_token') || 'dev-east',
  session: 's_' + Math.random().toString(36).slice(2, 10),
  busy: false,
};

const stream = document.getElementById('stream');
const input = document.getElementById('input');
const sendBtn = document.getElementById('send');
const tokenInput = document.getElementById('token');
const emptyBox = document.getElementById('empty');

const RATE_COL = /环比|同比|变化|增长|下降|占比|率|幅度|pct|ratio|rate|growth/i;

const COL_LABEL = {
  category: '品类', channel: '渠道', region: '区域', month: '月份', date: '日期',
  paid_gmv: '成交额', gmv: '成交额', amount: '金额', order_cnt: '订单数',
  order_count: '订单数', qty: '销量', buyer_cnt: '买家数',
  mom_pct: '环比', yoy_pct: '同比', refund_rate: '退款率', avg_price: '客单价',
};

function numOf(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (text === '' || !/^-?\d+(\.\d+)?$/.test(text)) return null;
  return Number(text);
}

function el(tag, cls) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  return node;
}

function label(status) {
  return { ok: '已作答', need_clarify: '需要澄清', rejected: '已拒绝' }[status] || status;
}

function fmtNumber(value, isRate) {
  if (value === null || value === undefined) return '—';
  if (typeof value !== 'number') return String(value);
  if (isRate) return value.toFixed(2) + '%';
  if (Number.isInteger(value)) return value.toLocaleString('zh-CN');
  return value.toLocaleString('zh-CN', { maximumFractionDigits: 2 });
}

function toast(text) {
  const bar = el('div', 'notice err');
  bar.textContent = text;
  stream.appendChild(bar);
  setTimeout(() => bar.remove(), 6000);
}

function scrollToEnd() {
  stream.scrollTop = stream.scrollHeight;
}

function appendUser(text) {
  if (emptyBox) emptyBox.remove();
  const wrap = el('div', 'msg user');
  const bubble = el('div', 'bubble');
  bubble.textContent = text;
  wrap.appendChild(bubble);
  stream.appendChild(wrap);
  scrollToEnd();
}

function appendPending() {
  const wrap = el('div', 'msg bot');
  const card = el('div', 'card');
  const meta = el('div', 'meta');
  meta.innerHTML = '<span class="spin"></span><span>正在处理…</span>';
  card.appendChild(meta);
  wrap.appendChild(card);
  stream.appendChild(wrap);
  scrollToEnd();
  return wrap;
}

async function ensureEcharts() {
  if (typeof echarts !== 'undefined') return true;
  return new Promise((resolve) => {
    const script = document.createElement('script');
    script.src = 'https://cdn.jsdelivr.net/npm/echarts@5.5.1/dist/echarts.min.js';
    script.onload = () => resolve(typeof echarts !== 'undefined');
    script.onerror = () => resolve(false);
    document.head.appendChild(script);
  });
}

function pickSeries(columns, rows) {
  if (!columns || columns.length < 2 || !rows || rows.length === 0) return null;
  let valueIndex = -1;
  for (let i = 1; i < columns.length; i += 1) {
    if (rows.every((row) => numOf(row[i]) !== null)) { valueIndex = i; break; }
  }
  if (valueIndex < 0) return null;
  return {
    labels: rows.map((row) => String(row[0] ?? '')),
    values: rows.map((row) => numOf(row[valueIndex]) ?? 0),
    name: COL_LABEL[columns[valueIndex]] || columns[valueIndex],
    isRate: RATE_COL.test(columns[valueIndex]),
  };
}

function drawChart(series) {
  const box = el('div', 'chart');
  if (typeof echarts === 'undefined') return null;
  setTimeout(() => {
    const chart = echarts.init(box);
    const palette = series.isRate
      ? series.values.map((v) => (v >= 0 ? '#d64545' : '#2f9e63'))
      : '#3b6fd4';
    chart.setOption({
      grid: { left: 56, right: 20, top: 26, bottom: 34 },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        data: series.labels,
        axisTick: { show: false },
        axisLabel: {
          interval: 0,
          color: '#4a5260',
          fontSize: 11,
          rotate: series.labels.length > 6 ? 30 : 0,
        },
      },
      yAxis: {
        type: 'value',
        axisLine: { show: false },
        splitLine: { lineStyle: { color: '#eef1f6' } },
        axisLabel: { color: '#8b93a1', fontSize: 11 },
      },
      series: [{
        name: series.name,
        type: 'bar',
        barMaxWidth: 46,
        data: series.values.map((value, index) => ({
          value,
          itemStyle: { color: Array.isArray(palette) ? palette[index] : palette },
        })),
      }],
    });
    window.addEventListener('resize', () => chart.resize());
  }, 0);
  return box;
}

function renderTable(columns, rows) {
  const table = el('table', 'grid');
  const headRow = el('tr');
  columns.forEach((name) => {
    const th = el('th');
    th.textContent = COL_LABEL[name] || name;
    if (COL_LABEL[name]) th.title = name;
    headRow.appendChild(th);
  });
  const thead = el('thead');
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = el('tbody');
  rows.forEach((row) => {
    const tr = el('tr');
    row.forEach((cell, index) => {
      const value = numOf(cell);
      const isRate = RATE_COL.test(columns[index] || '');
      const td = el('td', value !== null ? 'num' : '');
      td.textContent = fmtNumber(value !== null ? value : cell, isRate);
      if (value !== null && isRate) {
        td.classList.add(value >= 0 ? 'up' : 'down');
      }
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  return table;
}

function renderCitations(citations) {
  const box = el('div', 'cites');
  citations.forEach((cite, index) => {
    const item = el('details', 'cite');
    const summary = el('summary');
    const chunk = Number(cite.chunk_index);
    summary.textContent = `[${index + 1}] ${cite.source || '未知来源'} · 第 ${Number.isFinite(chunk) ? chunk + 1 : '?'} 段 · 相似度 ${Number(cite.score || 0).toFixed(3)}`;
    const body = el('p');
    body.textContent = cite.text || '';
    item.appendChild(summary);
    item.appendChild(body);
    box.appendChild(item);
  });
  return box;
}

function renderActions(traceId) {
  const bar = el('div', 'actions');
  const up = el('button');
  up.textContent = '有用';
  const down = el('button');
  down.textContent = '不准';
  const note = el('span', 'note');
  const buttons = [up, down];

  function bind(button, value) {
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        const res = await fetch(API + '/api/v1/feedback', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json; charset=utf-8',
            Authorization: 'Bearer ' + state.token,
          },
          body: JSON.stringify({ trace_id: traceId, feedback: value }),
        });
        if (!res.ok) {
          const detail = await res.json().catch(() => ({}));
          throw new Error(detail.detail || 'HTTP ' + res.status);
        }
        buttons.forEach((item) => {
          item.classList.remove('on');
          item.disabled = false;
        });
        button.classList.add('on');
        note.textContent = '已记录，谢谢';
      } catch (err) {
        buttons.forEach((item) => { item.disabled = false; });
        note.textContent = '提交失败：' + err.message;
      }
    });
  }

  bind(up, 1);
  bind(down, -1);
  bar.appendChild(up);
  bar.appendChild(down);
  bar.appendChild(note);
  return bar;
}

function renderMeta(data) {
  const metrics = data.metrics || {};
  const meta = el('div', 'meta');
  const badge = el('span', 'badge ' + data.status);
  badge.textContent = label(data.status);
  meta.appendChild(badge);
  [
    data.trace_id,
    (metrics.latency_ms || 0) + ' ms',
    (metrics.prompt_tokens || 0) + ' + ' + (metrics.completion_tokens || 0) + ' tok',
    '￥' + Number(metrics.cost_cny || 0).toFixed(6),
  ].forEach((text) => {
    const span = el('span');
    span.textContent = text;
    meta.appendChild(span);
  });
  return meta;
}

function appendLead(card, text) {
  const lead = el('p', 'lead');
  lead.textContent = text;
  card.appendChild(lead);
}

function appendResult(card, result) {
  if (!result || !result.columns || result.columns.length === 0) {
    if (result && result.error) {
      const notice = el('div', 'notice err');
      notice.textContent = result.error;
      card.appendChild(notice);
    }
    return;
  }
  const series = pickSeries(result.columns, result.rows);
  if (series) {
    const chart = drawChart(series);
    if (chart) card.appendChild(chart);
  }
  card.appendChild(renderTable(result.columns, result.rows));
  if (result.error) {
    const notice = el('div', 'notice err');
    notice.textContent = result.error;
    card.appendChild(notice);
  }
}

function appendAnswer(data) {
  const wrap = el('div', 'msg bot');
  const card = el('div', 'card');
  card.appendChild(renderMeta(data));

  if (data.status === 'need_clarify') {
    const notice = el('div', 'notice warn');
    notice.textContent = (data.clarify && data.clarify.question) || '需要补充一点信息才能继续。';
    card.appendChild(notice);
  } else if (data.status === 'rejected') {
    const notice = el('div', 'notice err');
    notice.textContent = (data.validation && data.validation.reason) || '这次请求被拒绝了。';
    card.appendChild(notice);
    if (data.answer) appendLead(card, data.answer);
    if (data.sql) card.appendChild(rawSql(data.sql));
  } else {
    if (data.answer) appendLead(card, data.answer);
    if (data.citations && data.citations.length) {
      card.appendChild(renderCitations(data.citations));
    }
    appendResult(card, data.result);
    if (data.sql) card.appendChild(rawSql(data.sql));
  }

  if (data.status === 'ok') {
    card.appendChild(renderActions(data.trace_id));
  }

  wrap.appendChild(card);
  stream.appendChild(wrap);
  scrollToEnd();
}

function rawSql(sql) {
  const details = el('details', 'raw');
  const summary = el('summary');
  summary.textContent = '看到执行的 SQL';
  const pre = el('pre');
  pre.textContent = sql;
  details.appendChild(summary);
  details.appendChild(pre);
  return details;
}

async function ask(question) {
  const text = question.trim();
  if (!text || state.busy) return;
  if (!state.token) {
    toast('先在右上角填 token 并保存。');
    return;
  }
  state.busy = true;
  sendBtn.disabled = true;
  appendUser(text);
  const pending = appendPending();
  try {
    const res = await fetch(API + '/api/v1/ask', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json; charset=utf-8',
        Authorization: 'Bearer ' + state.token,
      },
      body: JSON.stringify({ question: text, session_id: state.session }),
    });
    const data = await res.json().catch(() => ({}));
    pending.remove();
    if (res.status === 401) {
      toast('token 无效或缺失，检查右上角。');
      return;
    }
    if (!res.ok) {
      toast('请求失败（HTTP ' + res.status + '）：' + (data.detail || '未知错误'));
      return;
    }
    appendAnswer(data);
  } catch (err) {
    pending.remove();
    toast('网络不通：' + err.message);
  } finally {
    state.busy = false;
    sendBtn.disabled = false;
    input.focus();
  }
}

async function ping() {
  const dot = document.getElementById('dot');
  try {
    const res = await fetch(API + '/health');
    dot.className = 'dot ' + (res.ok ? 'ok' : 'bad');
    dot.title = res.ok ? '服务可达' : '服务异常 ' + res.status;
  } catch (err) {
    dot.className = 'dot bad';
    dot.title = '服务不可达，检查端口 8001';
  }
}

function autoGrow() {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 140) + 'px';
}

sendBtn.addEventListener('click', () => {
  const text = input.value;
  input.value = '';
  autoGrow();
  ask(text);
});

input.addEventListener('input', autoGrow);
input.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    sendBtn.click();
  }
});

document.getElementById('save-token').addEventListener('click', () => {
  state.token = tokenInput.value.trim();
  localStorage.setItem('dp_token', state.token);
  ping();
});

document.querySelectorAll('.sample').forEach((button) => {
  button.addEventListener('click', () => ask(button.textContent));
});

tokenInput.value = state.token;
ensureEcharts();
ping();
