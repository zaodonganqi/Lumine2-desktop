// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { normalizeLocale, useLocale } from './i18n';

const mouseButtons = { lmb: 'overlay.button.left', rmb: 'overlay.button.right', mmb: 'overlay.button.middle' };
const keyNames = {
  capslock: 'Caps Lock', pageup: 'Page Up', pagedown: 'Page Down', printscreen: 'Print Screen',
  up: '↑', down: '↓', left: '←', right: '→',
};
const activityLabels = { waiting_focus: 'play.client.waiting_focus', waiting_frame: 'play.client.waiting_frame' };
const skippedSteps = {
  discarded: 'overlay.step.skipped', interrupted: 'overlay.step.interrupted',
  inference_error: 'overlay.step.error', cancelled: 'overlay.step.cancelled',
};
// Bar colors come from OneDragon: its log level colors, with the state panel's yellow first row and cyan
// for the rest.
const levelColors = { error: '#ff7c7c', skipped: '#ffcb6b', idle: '#d0d0d0' };
const actionAccents = ['#ffd400', '#00e5ff'];

function keyLabel(key, t) {
  const value = key.toLowerCase();
  if (mouseButtons[value]) return t(mouseButtons[value]);
  if (value === 'space') return t('overlay.key.space');
  if (keyNames[value]) return keyNames[value];
  if (['altright', 'ctrlright', 'shiftright'].includes(value)) {
    return t('overlay.key.right', keyLabel(value.slice(0, -5), t));
  }
  return value.length === 1 || /^f\d+$/.test(value) ? value.toUpperCase() : value.charAt(0).toUpperCase() + value.slice(1);
}

function keyActions(slices, t) {
  const sequence = [];
  const labels = keys => keys.map(key => keyLabel(key, t)).join(t('overlay.input.together'));
  let previous = [];
  for (const [, keys] of slices) {
    const released = previous.filter(key => !keys.includes(key));
    const pressed = keys.filter(key => !previous.includes(key));
    if (released.length) sequence.push(t('overlay.input.release', labels(released)));
    if (pressed.length) sequence.push(t(sequence.length ? 'overlay.input.press' : 'overlay.input.hold', labels(pressed)));
    previous = keys;
  }
  return sequence.join(t('overlay.input.then'));
}

function operation(step, t) {
  if (step.status === 'empty_action') return t('overlay.input.idle');
  if (step.status !== 'executed') {
    if (step.discard_reason === 'observation_expired') return t('overlay.step.expired');
    if (step.discard_reason === 'game_focus_changed') return t('overlay.step.focusChanged');
    if (step.discard_reason === 'refresh_after_reasoning') return t('overlay.step.refresh');
    return t(skippedSteps[step.status] || 'overlay.step.skipped');
  }
  // Mouse deltas are spread across six slices. Sum them to describe the actual movement.
  let dx = 0;
  let dy = 0;
  let wheel = 0;
  for (const [[x, y, scroll]] of step.actions) {
    dx += x;
    dy += y;
    wheel += scroll;
  }
  const actions = [];
  const keyboard = keyActions(step.actions, t);
  if (keyboard) actions.push(keyboard);
  if (dx || dy) {
    const horizontal = dx === 0 ? '' : t(dx < 0 ? 'overlay.direction.left' : 'overlay.direction.right');
    const vertical = dy === 0 ? '' : t(dy < 0 ? 'overlay.direction.up' : 'overlay.direction.down');
    const direction = horizontal && vertical ? t('overlay.direction.diagonal', horizontal, vertical) : horizontal || vertical;
    actions.push(t('overlay.input.move', direction));
  }
  if (wheel) actions.push(t(wheel > 0 ? 'overlay.input.scrollUp' : 'overlay.input.scrollDown'));
  return actions.length ? actions.join(' · ') : t('overlay.input.idle');
}

function actionAccent(step, index) {
  if (step.status === 'inference_error') return levelColors.error;
  if (step.status === 'discarded' || step.status === 'interrupted' || step.status === 'cancelled') return levelColors.skipped;
  return actionAccents[Math.min(index, 1)];
}

// The host clips its window to these panels, so it needs each panel's rectangle and corner.
function publishLayout(element) {
  const panels = [];
  for (const node of element.querySelectorAll('.overlay-panel')) {
    const { left, top, right, bottom } = node.getBoundingClientRect();
    panels.push(Math.floor(left), Math.floor(top), Math.ceil(right), Math.ceil(bottom),
      Math.min(Number(node.dataset.radius) * 2, right - left, bottom - top));
  }
  window.chrome?.webview?.postMessage({
    channel: 'overlay:layout', width: window.innerWidth, height: window.innerHeight, panels,
  });
}

function RecentOperations({ steps, t }) {
  const title = t('overlay.operations');
  return <section className="overlay-panel overlay-operations" data-radius="8" aria-label={title}>
    <div className="overlay-heading">
      <span>{title}</span>
      <span className="overlay-tag">ACTION</span>
      {steps.some(step => Number.isFinite(step.latency_ms)) &&
        <span className="overlay-heading-note">{t('overlay.inferenceTime')}</span>}
    </div>
    <div className="overlay-lines">
      {steps.map((step, index) => <div className="overlay-row overlay-operation" key={step.step}>
        <span className="overlay-bar" style={{ '--bar': actionAccent(step, index) }} />
        <span className="overlay-step">#{step.step}</span>
        <span className="overlay-operation-text">{operation(step, t)}</span>
        <span className="overlay-step overlay-seconds">{Number.isFinite(step.latency_ms)
          ? t('overlay.seconds', (step.latency_ms / 1000).toFixed(2)) : ''}</span>
      </div>)}
    </div>
  </section>;
}

function OverlayThoughts({ title, lines, t }) {
  return <section className="overlay-panel overlay-thoughts" data-radius="8" aria-label={title}>
    <div className="overlay-heading">
      <span>{title}</span>
      <span className="overlay-tag">REASON</span>
    </div>
    <div className="overlay-lines">
      {lines.length ? lines.map((line, index) => <div className="overlay-row" key={index}>
        <span className="overlay-bar" />
        <p>{line}</p>
      </div>) : <div className="overlay-row overlay-idle">
        <span className="overlay-bar" />
        <p>{t('overlay.waiting')}</p>
      </div>}
    </div>
  </section>;
}

export function GameOverlay() {
  const { setLocale, t } = useLocale();
  const [feed, setFeed] = useState({ thoughts: [], steps: [], activity: null });
  const panel = useRef(null);

  useEffect(() => {
    const host = window.chrome?.webview;
    const element = panel.current;
    if (!host || !element) return;
    const receive = ({ data }) => {
      if (data?.channel === 'locale') setLocale(normalizeLocale(data.locale));
      else if (Array.isArray(data?.thoughts) && Array.isArray(data?.steps)) setFeed(data);
    };
    const publish = () => publishLayout(element);
    const observer = new ResizeObserver(publish);
    observer.observe(element);
    window.addEventListener('resize', publish);
    host.addEventListener('message', receive);
    host.postMessage('overlay:ready');
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', publish);
      host.removeEventListener('message', receive);
    };
  }, [setLocale]);
  // Panels appear, disappear and change size with every feed or language update.
  useLayoutEffect(() => {
    if (panel.current) publishLayout(panel.current);
  });

  const showSteps = feed.steps.length > 0;
  const activity = activityLabels[feed.activity];
  return <div className="game-overlay">
    <aside ref={panel} className="overlay-hud">
      {activity && <p className="overlay-panel overlay-status" data-radius="18">{t(activity)}</p>}
      {(feed.thoughts.length > 0 || (!activity && !showSteps)) &&
        <OverlayThoughts title={t('overlay.reasoning')} lines={feed.thoughts} t={t} />}
      {showSteps && <RecentOperations steps={feed.steps} t={t} />}
    </aside>
  </div>;
}
