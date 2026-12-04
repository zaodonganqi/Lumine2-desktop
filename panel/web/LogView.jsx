// SPDX-License-Identifier: GPL-3.0-only
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useText } from './i18n';

const rowHeight = 21;
const inset = 12;
const overscan = 6;
const emptySizes = new Map();

function rowAt(offsets, top) {
  let first = 0;
  let last = offsets.length - 2;
  while (first < last) {
    const middle = Math.floor((first + last + 1) / 2);
    if (offsets[middle] + inset <= top) first = middle;
    else last = middle - 1;
  }
  return first;
}

function VirtualLog({ rows, title }) {
  const scroller = useRef(null);
  const following = useRef(true);
  const previous = useRef(null);
  const assignedTop = useRef(null);
  const [view, setView] = useState({ top: 0, width: 0, height: 0 });
  const [sizes, setSizes] = useState({ width: 0, heights: emptySizes });
  const heights = sizes.width === view.width ? sizes.heights : emptySizes;
  const layout = useMemo(() => {
    const offsets = [0];
    const index = new Map();
    rows.forEach(([id], i) => {
      index.set(id, i);
      offsets.push(offsets[i] + (heights.get(id) ?? rowHeight));
    });
    return { rows, offsets, index };
  }, [rows, heights]);

  const syncView = useCallback(() => {
    const { scrollTop: top, clientWidth: width, clientHeight: height } = scroller.current;
    setView(old => old.top === top && old.width === width && old.height === height ? old : { top, width, height });
  }, []);

  useLayoutEffect(() => {
    const observer = new ResizeObserver(syncView);
    observer.observe(scroller.current);
    return () => observer.disconnect();
  }, [syncView]);

  useLayoutEffect(() => {
    const node = scroller.current;
    const old = previous.current;
    let top = node.scrollTop;
    if (following.current) {
      top = Math.max(0, node.scrollHeight - node.clientHeight);
    } else if (old && old.layout !== layout) {
      // Use the first visible line as the reading anchor when the window's head advances.
      const anchor = rowAt(old.layout.offsets, old.top);
      const next = layout.index.get(old.layout.rows[anchor][0]);
      if (next === undefined) {
        top = 0;
      } else {
        const withinRow = old.top - old.layout.offsets[anchor] - inset;
        const size = layout.offsets[next + 1] - layout.offsets[next];
        top = layout.offsets[next] + inset + Math.min(withinRow, size - 1);
      }
    }
    if (Math.abs(node.scrollTop - top) > 0.5) {
      node.scrollTop = top;
      assignedTop.current = node.scrollTop;
    }
    previous.current = { layout, top: node.scrollTop };
    syncView();
  }, [layout, view.width, view.height, syncView]);

  const { offsets } = layout;
  const start = view.height ? Math.max(0, rowAt(offsets, view.top) - overscan) : Math.max(0, rows.length - overscan);
  const end = view.height ? Math.min(rows.length, rowAt(offsets, view.top + view.height) + overscan + 1) : rows.length;

  useLayoutEffect(() => {
    const node = scroller.current;
    if (!view.width || view.width !== node.clientWidth) return;
    let updated;
    for (const [id] of heights) {
      if (!layout.index.has(id)) {
        updated ??= new Map(heights);
        updated.delete(id);
      }
    }
    for (const line of node.firstElementChild.children) {
      const id = line.dataset.logRow;
      const height = line.offsetHeight;
      if (height && height !== (heights.get(id) ?? rowHeight)) {
        updated ??= new Map(heights);
        if (height === rowHeight) updated.delete(id);
        else updated.set(id, height);
      }
    }
    if (updated) setSizes({ width: view.width, heights: updated });
  }, [layout, heights, start, end, view.width]);

  function handleScroll(event) {
    const { scrollTop, scrollHeight, clientHeight } = event.currentTarget;
    if (scrollTop !== assignedTop.current) following.current = scrollHeight - clientHeight - scrollTop <= 2;
    assignedTop.current = null;
    if (previous.current) previous.current.top = scrollTop;
    syncView();
  }

  return <div ref={scroller} className="log-output" role="region" aria-label={title} tabIndex={0} onScroll={handleScroll}>
    <div className="log-list" style={{ height: offsets[rows.length] + 2 * inset }}>
      {rows.slice(start, end).map(([id, line], index) => <p key={id} data-log-row={id} className="log-line"
        style={{ top: offsets[start + index] + inset }}>{line}</p>)}
    </div>
  </div>;
}

export function LogView({ stream, title }) {
  const t = useText();
  const [rows, setRows] = useState(undefined);

  useEffect(() => {
    const controller = new AbortController();
    let timer;
    let etag;
    async function poll() {
      try {
        const response = await fetch(`/api/logs/${stream}`, {
          cache: 'no-store', signal: controller.signal, headers: etag ? { 'If-None-Match': etag } : {},
        });
        if (response.status === 304) return;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const result = await response.json();
        if (!controller.signal.aborted) {
          etag = response.headers.get('ETag');
          setRows(result.rows);
        }
      } catch {
        if (!controller.signal.aborted) setRows(current => current === undefined ? null : current);
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(poll, 1000);
      }
    }
    poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [stream]);

  if (rows?.length) return <VirtualLog rows={rows} title={title} />;
  return <p className="log-empty muted" role="status">{t(rows === undefined ? 'logs.loading'
    : rows === null ? 'logs.unavailable' : 'logs.empty')}</p>;
}
