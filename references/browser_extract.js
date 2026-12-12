// Pass this async function as the `function` argument to chrome-devtools `evaluate_script`
// on the open `https://jsgl.slt.zj.gov.cn/zjsl/company` page (omit `filePath`).
// Set `allowPartial = true` only after the user explicitly confirms downloading a truncated page.
async () => {
  const allowPartial = false;
  const skipTaskStatuses = new Set(['已作废', '待接收']);
  const minIntervalMs = 500; // <= 2 req/s polite throttle for reportfiletrans
  const maxRetries = 3;

  const iframe = document.querySelector('iframe.active-iframe');
  if (!iframe) return { error: '未找到 active-iframe，请先在 Chrome 打开「报告流转」页面' };
  const doc = iframe.contentDocument;
  const app = doc.querySelector('#app')?.__vue__;
  if (!app) return { error: '未找到页面 Vue 实例，请确认已在「报告流转」列表页' };

  let rows = null;
  let tableTotal = null;
  let pageLimit = null;
  const visited = new Set();
  const stack = [app];
  while (stack.length) {
    const vm = stack.pop();
    if (!vm || visited.has(vm)) continue;
    visited.add(vm);
    if (Array.isArray(vm.$data?.data) && vm.$data.data.length > 0 && vm.$data.data[0]?.report_sn) {
      rows = vm.$data.data;
      tableTotal = vm.$data.total ?? vm.$data.pageTotal ?? vm.$data.count ?? null;
      pageLimit = vm.$data.limit ?? vm.$data.pageSize ?? vm.$data.searchForm?.limit ?? null;
      break;
    }
    if (vm.$children) stack.push(...vm.$children);
  }
  if (!rows) return { error: '当前页面未找到包含 report_sn 的报告列表数据' };

  const isTruncated = typeof tableTotal === 'number' && tableTotal > rows.length;
  const byTaskStatus = {};
  const byStatus = {};
  const skipped = [];
  const targets = [];

  for (const r of rows) {
    byTaskStatus[r.task_status_name] = (byTaskStatus[r.task_status_name] || 0) + 1;
    byStatus[r.status_name] = (byStatus[r.status_name] || 0) + 1;

    if (skipTaskStatuses.has(r.task_status_name) || !r.report_file_url) {
      skipped.push({
        id: r.id,
        report_sn: r.report_sn,
        task_status_name: r.task_status_name,
        status_name: r.status_name,
        reason: skipTaskStatuses.has(r.task_status_name) ? r.task_status_name : '无PDF文件'
      });
    } else {
      targets.push({
        id: r.id,
        report_sn: r.report_sn,
        task_status_name: r.task_status_name,
        status_name: r.status_name,
        report_file_url: r.report_file_url
      });
    }
  }

  if (isTruncated && !allowPartial) {
    return {
      isTruncated: true,
      tableTotal,
      pageLimit,
      totalRows: rows.length,
      first3: rows.slice(0, 3).map(r => r.report_sn),
      last3: rows.slice(-3).map(r => r.report_sn),
      byTaskStatus,
      byStatus,
      skippedCount: skipped.length,
      targetCount: targets.length,
      warning: `网页共 ${tableTotal} 条记录，但当前页仅加载了 ${rows.length} 条。请先在页面底部调大每页条数，或确认仅下载当前页。`
    };
  }

  const results = [];
  let lastReqMs = 0;

  for (const item of targets) {
    let signedUrl = null;
    let err = null;
    for (let attempt = 1; attempt <= maxRetries; attempt++) {
      const waitMs = minIntervalMs - (performance.now() - lastReqMs);
      if (waitMs > 0) await new Promise(res => setTimeout(res, waitMs));
      lastReqMs = performance.now();
      try {
        const qs = new URLSearchParams({ fileUrl: item.report_file_url, agent: '1' });
        const resp = await fetch(`/zjsl/company/standingbook/reportfiletrans/?${qs.toString()}`, {
          headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' }
        });
        if (!resp.ok) {
          const body = (await resp.text()).slice(0, 300);
          err = `HTTP ${resp.status}: ${body}`;
          if (resp.status !== 429 && resp.status < 500) break;
        } else {
          const json = await resp.json();
          if (json && json.status === 200 && json.data) {
            signedUrl = json.data;
            err = null;
            break;
          }
          err = `status=${json?.status} msg=${json?.msg}`;
        }
      } catch (e) {
        err = e.message;
      }
      await new Promise(res => setTimeout(res, 500 * (2 ** (attempt - 1))));
    }
    results.push({
      id: item.id,
      report_sn: item.report_sn,
      task_status_name: item.task_status_name,
      status_name: item.status_name,
      signed_url: signedUrl,
      error: err
    });
  }

  const okCount = results.filter(r => r.signed_url).length;
  const failed = results.filter(r => !r.signed_url);
  const nonIssued = results
    .filter(r => r.status_name && r.status_name !== '已签发')
    .map(r => ({ report_sn: r.report_sn, status_name: r.status_name }));

  return {
    isTruncated,
    tableTotal,
    pageLimit,
    totalRows: rows.length,
    first3: rows.slice(0, 3).map(r => r.report_sn),
    last3: rows.slice(-3).map(r => r.report_sn),
    byTaskStatus,
    byStatus,
    skippedCount: skipped.length,
    skipped,
    nonIssued,
    targetCount: targets.length,
    okCount,
    failedCount: failed.length,
    failed,
    results
  };
}
