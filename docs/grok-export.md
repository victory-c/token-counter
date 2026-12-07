# Importing Grok (xAI) usage

Grok Bot, Grok Build (formerly Cursor) and Grok chat run in xAI's cloud, so
there is no local log to scan. The grok.com dashboard (Usage page) lists every
usage event; this page explains how to turn those into a file the `grok`
adapter reads.

## Export

1. Sign in at <https://grok.com/dashboard/usage>.
2. Open the browser console on that page and paste the snippet below. It reads
   the same usage-event list the page shows (31-day windows, 100 events per
   page, two requests at a time with back-off on HTTP 429), keeps **only token
   counts, model, product and cost**, groups them into 6-hour blocks in
   Pacific time, and downloads `grok-usage-<date>.json`.
3. Move the file into `~/.tokenburn/imports/grok/` and run a scan
   (`tokencounter report --from <date> --to <date>`). Newer files win for the same block,
   so re-exporting an overlapping range updates rows instead of adding them.

```js
(async () => {
  const START = '2026-10-23', TZ = 'America/Los_Angeles';
  const sleep = ms => new Promise(z => setTimeout(z, ms));
  const norm = k => k.toLowerCase().replace(/\s+/g, '-');
  const fmt = new Intl.DateTimeFormat('en-CA', { timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', hourCycle: 'h23' });
  const page = async (s, e, cursor) => {
    const q = new URLSearchParams({ scope: 'user', startTime: s, endTime: e, pageSize: '100' });
    if (cursor) q.set('cursor', cursor);
    for (let t = 0; t < 10; t++) {
      const r = await fetch('/dashboard/api/dashboard/v2/query-billing-items?' + q);
      if (r.ok) return r.json();
      if (r.status !== 429 && r.status < 500) throw new Error('HTTP ' + r.status);
      await sleep((+r.headers.get('retry-after') || 4 * (t + 1)) * 1000);
    }
    throw new Error('gave up');
  };
  const agg = {};
  const days = [];
  for (let d = new Date(START + 'T00:00:00Z'); d < new Date(Date.now() + 864e5); d = new Date(+d + 864e5)) days.push(d);
  const doDay = async d => {
    let cur = null;
    do {
      const j = await page(d.toISOString(), new Date(+d + 864e5).toISOString(), cur);
      for (const it of j.data) {
        const u = {};
        for (const [k, v] of Object.entries(it.usage || {})) u[norm(k)] = (u[norm(k)] || 0) + +v;
        const p = fmt.formatToParts(new Date(it.eventTime)), g = k => p.find(x => x.type === k).value;
        const key = [`${g('year')}-${g('month')}-${g('day')}`, Math.floor(+g('hour') / 6) * 6, it.product || '', (it.displayExtras || {}).model || '', it.usageType || ''].join('|');
        const a = agg[key] ||= [0, 0, 0, 0, 0, 0];
        a[0] += u['prompt-text-tokens'] || 0; a[1] += u['completion-text-tokens'] || 0;
        a[2] += u['cache-write-text-tokens'] || 0; a[3] += u['cached-prompt-text-tokens'] || 0;
        a[4] += +((it.pricing || {}).contracted || 0); a[5]++;
      }
      cur = j.pagination?.hasMore ? j.pagination.nextCursor : null;
      await sleep(200);
    } while (cur);
  };
  const q = days.slice();
  await Promise.all([0, 1].map(async () => { while (q.length) await doDay(q.shift()); }));
  const rows = Object.entries(agg).map(([k, a]) => {
    const [date, h, product, model, usage_type] = k.split('|');
    return { local_date: date, local_hour: +h, timezone: TZ, product, model, usage_type,
      prompt: a[0], completion: a[1], cache_write: a[2], cache_read: a[3], cost_usd: +a[4].toFixed(6), requests: a[5] };
  });
  const blob = new Blob([JSON.stringify({ source: 'grok.com/dashboard/usage', rows })], { type: 'application/json' });
  Object.assign(document.createElement('a'), { href: URL.createObjectURL(blob), download: `grok-usage-${new Date().toISOString().slice(0, 10)}.json` }).click();
})();
```

## File format

```json
{"source": "grok.com/dashboard/usage", "rows": [
  {"local_date": "2026-12-04", "local_hour": 12, "timezone": "America/Los_Angeles",
   "product": "grok-bot", "model": "grok-bot-default", "usage_type": "included",
   "prompt": 1200, "completion": 300, "cache_write": 0, "cache_read": 9000,
   "cost_usd": 0.0, "requests": 4}]}
```

A row may instead carry an ISO `hour` timestamp (e.g. `2026-12-04T23:00:00Z`)
in place of `local_date`/`local_hour`/`timezone`.

xAI meters prompt, cached prompt, cache write and completion tokens
separately; they add up to each event's total. `cost_usd` is what xAI drew
from purchased credits ("on_demand" usage); usage included in the
subscription is 0. There is no public API price for the `grok-bot-*` models,
so these rows show tokens but no API-equivalent cost.

The dashboard's own daily totals (the chart on the Usage page) can differ
from the event list by a fraction of a percent on some days.
