// Bounded retry queue logic (pure, unit-testable). The queue itself lives in chrome.storage.session (memory only), so a daemon
// restart or a service-worker suspension does not lose samples; a browser restart does, and what it held was at most 570 s old.

/** Everything except `ts` and `reason`: two samples with equal signatures describe the same state. */
export function signatureOf(payload) {
  const { ts, reason, ...rest } = payload; // eslint-disable-line no-unused-vars
  return JSON.stringify(rest);
}

/**
 * Append `payload` to `queue` and return { queue, dropped, coalesced }.
 *
 * Coalescing: while the daemon is unreachable the state usually does not change for minutes, and
 * every heartbeat would add an identical sample. When the last two queued samples and the new
 * one all have the same signature, the newest replaces the middle one. The queue then keeps the
 * first and the latest sample of an unchanged period, which is enough for the daemon to know
 * "state S from t1 to t3" (it attributes time between consecutive samples).
 *
 * Bounds: the oldest samples are dropped while the queue exceeds `maxItems` or `maxBytes`.
 */
export function enqueue(queue, payload, { maxItems, maxBytes }) {
  const q = queue.slice();
  const n = q.length;
  let coalesced = false;
  if (n >= 2) {
    const sig = signatureOf(payload);
    if (signatureOf(q[n - 1]) === sig && signatureOf(q[n - 2]) === sig) {
      q[n - 1] = payload;
      coalesced = true;
    }
  }
  if (!coalesced) q.push(payload);

  let dropped = 0;
  while (q.length > maxItems) {
    q.shift();
    dropped++;
  }
  if (q.length > 1) {
    let bytes = JSON.stringify(q).length;
    while (q.length > 1 && bytes > maxBytes) {
      const removed = q.shift();
      bytes -= JSON.stringify(removed).length + 1;
      dropped++;
    }
  }
  return { queue: q, dropped, coalesced };
}

/**
 * Drop samples older than `maxAgeS` (seconds). The daemon answers `400 bad_ts` for anything older
 * than 10 minutes, and a 400 is "never retry", so such a sample is dead weight: it would cost a
 * request per sample after a long outage and make the badge flip to "rejected". Returns
 * { queue, dropped }; the same array when nothing is stale.
 */
export function pruneStale(queue, nowS, maxAgeS) {
  let cut = 0;
  while (cut < queue.length && nowS - queue[cut].ts > maxAgeS) cut++;
  return cut === 0 ? { queue, dropped: 0 } : { queue: queue.slice(cut), dropped: cut };
}

/** Retry delay for the n-th consecutive failure (1-based). */
export function backoffMs(failures, table) {
  if (failures <= 0) return 0;
  return table[Math.min(failures, table.length) - 1];
}
