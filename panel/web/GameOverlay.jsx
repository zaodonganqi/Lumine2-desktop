// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useState } from 'react';
import { Badge } from '@pudding/ui/Badge';
import { EmptyState } from '@pudding/ui/EmptyState';
import { MotionSwitch } from '@pudding/ui/controls/MotionSwitch';
import { ChatIcon } from '@pudding/ui/icons/icons';
import { normalizeLocale, useLocale } from './i18n';

function OverlayPane({ title, lines, empty }) {
  return <section className="overlay-pane" aria-label={title}>
    <Badge>{title}</Badge>
    <MotionSwitch kind="panel" className="overlay-feed" viewKey={lines.length ? 'log' : 'empty'}>
      {lines.length ? <div className="overlay-lines">
        {lines.map((line, index) => <p key={index}>{line}</p>)}
      </div> : <EmptyState icon={<ChatIcon />} title={empty} />}
    </MotionSwitch>
  </section>;
}

export function GameOverlay() {
  const { setLocale, t } = useLocale();
  const [feed, setFeed] = useState({ thoughts: [], logs: [] });

  useEffect(() => {
    const host = window.chrome?.webview;
    const receive = ({ data }) => {
      if (data?.channel === 'locale') setLocale(normalizeLocale(data.locale));
      else if (Array.isArray(data?.thoughts) && Array.isArray(data?.logs)) setFeed(data);
    };
    host?.addEventListener('message', receive);
    host?.postMessage('overlay:ready');
    return () => host?.removeEventListener('message', receive);
  }, [setLocale]);

  return <div className="game-overlay">
    <OverlayPane title={t('overlay.reasoning')} lines={feed.thoughts} empty={t('overlay.reasoningEmpty')} />
    <OverlayPane title={t('overlay.logs')} lines={feed.logs} empty={t('overlay.logsEmpty')} />
  </div>;
}
