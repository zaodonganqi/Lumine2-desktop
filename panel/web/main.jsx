// SPDX-License-Identifier: GPL-3.0-only
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Button } from '@pudding/ui/Button';
import { FormField } from '@pudding/ui/FormField';
import { Checkbox } from '@pudding/ui/controls/Checkbox';
import { Select } from '@pudding/ui/controls/Select';
import { SlidingTabs } from '@pudding/ui/controls/SlidingTabs';
import { TextField } from '@pudding/ui/controls/TextField';
import { MotionSwitch } from '@pudding/ui/controls/MotionSwitch';
import { ConfirmDialog } from '@pudding/ui/overlay/ConfirmDialog';
import { Dialog } from '@pudding/ui/overlay/Dialog';
import { PlayIcon, StopIcon, SettingsIcon } from '@pudding/ui/icons/icons';
import '@pudding/ui/styles.css';
import '@pudding/ui/motion.css';
import brandIcon from '../../launcher/lumine2.ico';
import { GameOverlay } from './GameOverlay';
import { LogView } from './LogView';
import { ModelSettingsDialog } from './ModelSettings';
import { ConnectionSettingsDialog } from './ConnectionSettings';
import { languageOptions, LocaleProvider, normalizeLocale, translate, useLocale, useText } from './i18n';
import './app.css';

const brandIconUrl = new URL(brandIcon, import.meta.url).href;
const protocol = 'lumine2-windows-panel/1';
const checkPriority = { fail: 0, warn: 1, info: 2 };
const setupPhases = new Set(['checking', 'preparing_runtime', 'downloading', 'verifying', 'importing']);
const transferStages = new Set(['downloading', 'installing', 'verifying']);
const activeClientStates = new Set(['running', 'countdown', 'waiting_focus', 'waiting_frame']);
const logTitles = { 'setup-logs': 'logs.setup', 'client-logs': 'logs.client', 'server-logs': 'logs.server' };
const gb = size => `${(size / 1e9).toFixed(1)} GB`;
const vram = (size, unit) => Number.isFinite(size) ? formatSize(size * (unit === 'MB' ? 1e6 : 2 ** 20)) : '—';

function gameTitle(t, id) {
  const key = `game.${id}`;
  const title = t(key);
  return title === key ? id : title;
}

function formatSize(size) {
  if (size >= 1e9) return gb(size);
  if (size >= 1e6) return (size / 1e6).toFixed(1) + ' MB';
  if (size >= 1e3) return (size / 1e3).toFixed(1) + ' KB';
  return Math.round(size) + ' B';
}

function boundedProgress(done, total) {
  if (!Number.isFinite(done) || !Number.isFinite(total) || total <= 0) return undefined;
  return Math.min(Math.max(0, done), total);
}

async function read(path, signal) {
  const reply = await fetch(path, { cache: 'no-store', signal });
  if (!reply.ok) throw new Error(translate(document.documentElement.lang, 'app.offline', document.title));
  return reply.json();
}

async function post(path, body = {}) {
  const reply = await fetch(path, { method: 'POST', body: JSON.stringify(body), headers: {
    'Content-Type': 'application/json', 'X-Lumine2-Panel': protocol,
  } });
  const result = await reply.json();
  if (!reply.ok || !result.ok) {
    throw new Error(result.error || translate(document.documentElement.lang, 'common.operationFailed'));
  }
  return result;
}

function StatusBadge({ tone = 'info', pulse = false, live = false, children }) {
  return <span className="badge" data-tone={tone} data-pulse={pulse} role={live ? 'status' : undefined}>{children}</span>;
}

function FileTransferProgress({ file, stage }) {
  const t = useText();
  const fileStage = file.stage || stage;
  const value = boundedProgress(file.done, file.total);
  return <li className="file-transfer">
    <div className="file-transfer-label">
      <span className="file-transfer-name">{file.name}</span>
      {transferStages.has(fileStage) && <span className="muted">{t(`transfer.${fileStage}`)}</span>}
    </div>
    {fileStage === 'downloading' && <>
      {value !== undefined && <p className="file-transfer-size">{formatSize(value)} / {formatSize(file.total)}</p>}
      <progress className="transfer-track" aria-label={t('transfer.fileProgress', file.name)}
        value={value} max={value === undefined ? 1 : file.total} />
    </>}
  </li>;
}

function TransferProgress({ label, progress, detail }) {
  const t = useText();
  const { done, total, stage, unit, rate, name } = progress || {};
  const files = progress?.files ?? [];
  const value = boundedProgress(done, total);
  const measured = value !== undefined;
  const speed = Number.isFinite(rate) && rate > 0 && unit === 'bytes'
    && (!stage || stage === 'downloading');
  const percent = measured ? Math.floor(1000 * value / total) / 10 : undefined;
  return <div className="transfer-progress">
    {(measured || speed) && <div className="transfer-summary">
      <div className="transfer-amount">
        {measured && <span>{unit === 'files' ? t(total === 1 ? 'transfer.files.one' : 'transfer.files.other', value, total)
          : (formatSize(value) + ' / ' + formatSize(total))}</span>}
        {speed && <span className="muted">{formatSize(rate)}/s</span>}
      </div>
      {measured && <strong>{percent}%</strong>}
    </div>}
    <progress className="transfer-track" aria-label={label} value={value} max={measured ? total : 1} />
    {files.length > 0 ? <ul className="file-transfers" aria-label={t('transfer.active')}>
      {files.map(file => <FileTransferProgress key={file.name} file={file} stage={stage} />)}
    </ul> : (name || (!measured ? detail : '')) && <p className="transfer-detail muted">{name || detail}</p>}
  </div>;
}

function CheckList({ rows }) {
  const t = useText();
  return <ul>
    {rows.map(row => <li key={row.key}>
      <details open={row.level === 'fail' || undefined}>
        <summary>
          <span>{row.title}</span>
          {row.level !== 'ok' && <StatusBadge tone={row.level}>{t(`check.level.${row.level}`)}</StatusBadge>}
        </summary>
        <div className="check-detail">
          {row.detail && <p>{row.detail}</p>}
          {row.fix && <p>{row.fix}</p>}
          {row.links.map(([label, url]) => <a href={url} key={url} target="_blank" rel="noreferrer">{label}</a>)}
          {!row.detail && !row.fix && !row.links.length && <p>{t('checks.noAction')}</p>}
        </div>
      </details>
    </li>)}
  </ul>;
}

function CheckRows({ setup, blocked, working, perform, open }) {
  const t = useText();
  const rows = setup?.checks || [];
  const attention = rows.filter(row => row.level !== 'ok')
    .sort((a, b) => checkPriority[a.level] - checkPriority[b.level]);
  const passed = rows.filter(row => row.level === 'ok');
  return <section className="surface checks" aria-labelledby="checks-title">
    <div className="heading">
      <h2 id="checks-title">{t('checks.title')}</h2>
      {setup?.phase === 'checking' && <StatusBadge pulse>{t('checks.running')}</StatusBadge>}
    </div>
    {!rows.length && <div className="empty" role="status">
      {t(setup?.error ? 'checks.incomplete' : 'checks.initial')}
    </div>}
    {attention.length > 0 && <CheckList rows={attention} />}
    {passed.length > 0 && <details className="passed-checks">
      <summary>{t(passed.length === 1 ? 'checks.passed.one' : 'checks.passed.other', passed.length)}</summary>
      <div><CheckList rows={passed} /></div>
    </details>}
    <div className="actions check-actions">
      <Button variant="subtle" disabled={blocked || working}
        onClick={() => perform('/api/setup/check')}>{t('checks.retry')}</Button>
      <Button variant="subtle" disabled={blocked} onClick={() => open('setup-logs')}>{t('logs.setup')}</Button>
    </div>
  </section>;
}

function RuntimeSetup({ runtime, installing, working, blocked, perform, clientOnly }) {
  const t = useText();
  const ready = runtime.state === 'ready';
  const progress = runtime.progress;
  const title = t(clientOnly ? 'setup.runtime.client' : 'setup.runtime.inference');
  return <section className="surface" aria-labelledby="runtime-title">
    <div className={ready && !installing ? 'heading heading-compact' : 'heading'}>
      <h2 id="runtime-title">{title}</h2>
      <StatusBadge tone={ready ? 'ok' : 'info'} pulse={installing}>
        {t(installing ? (transferStages.has(progress?.stage) ? `transfer.${progress.stage}` : 'setup.runtime.preparing')
          : ready ? 'common.ready' : 'setup.runtime.needed')}
      </StatusBadge>
    </div>
    {installing ? <>
      <TransferProgress label={t('setup.runtime.progress', title)} progress={progress} />
      <div className="actions">
        <Button disabled={blocked} onClick={() => perform('/api/setup/pause')}>{t('setup.runtime.cancel')}</Button>
      </div>
    </> : !ready && <>
      <p className="muted">{runtime.download_bytes > 0
        ? t('setup.runtime.firstRunSize', title, formatSize(runtime.download_bytes))
        : t('setup.runtime.firstRun', title)}</p>
      <div className="actions">
        <Button disabled={blocked || working} onClick={() => perform('/api/setup/runtime')}>
          {t(clientOnly ? 'setup.runtime.installClient' : 'setup.runtime.installInference')}
        </Button>
      </div>
    </>}
  </section>;
}

function Setup({ setup, server, blocked, perform, open, start, mode, showPlay }) {
  const t = useText();
  const phase = setup?.phase;
  const working = setupPhases.has(phase);
  const progress = setup?.progress;
  const installing = phase === 'preparing_runtime';
  const modelWorking = working && phase !== 'checking' && !installing;
  const runtime = setup?.runtime;
  if (mode === 'client') return <>
    <div className="page-heading"><h1>{t('setup.client')}</h1>
      <Button variant="primary" disabled={blocked || runtime?.state !== 'ready'} onClick={showPlay}>
        <PlayIcon />{t('setup.openPlay')}
      </Button>
    </div>
    {runtime?.online && <RuntimeSetup runtime={runtime} installing={installing} working={working}
      blocked={blocked} perform={perform} clientOnly />}
    <Button type="button" variant="subtle" className="log-trigger" disabled={blocked}
      onClick={() => open('setup-logs')}>{t('logs.setup')}</Button>
    {setup?.note && <p className="result" role="status">{setup.note}</p>}
    {setup?.error && <p className="result error" role="alert">{setup.error}</p>}
  </>;
  const complete = setup?.model.state === 'ok';
  const failedCheck = setup?.checks.find(row => row.level === 'fail');
  const canLaunch = setup?.checks.length && !failedCheck;
  const canResume = setup?.model.state === 'partial';
  const modelStatus = complete ? 'setup.model.complete' : canResume ? 'setup.model.resume' : 'setup.runtime.needed';
  const downloadModelLabel = complete ? 'setup.model.repair' : canResume ? 'setup.model.resumeDownload' : 'setup.model.download';
  const serverActive = ['ready', 'loading'].includes(server?.state);
  let nextStep;
  if (!serverActive && failedCheck) nextStep = t('setup.prepareChecks');
  else if (!serverActive && !complete && setup?.checks.length && !working) {
    nextStep = t('setup.importExisting');
  }
  return <>
    <div className="page-heading">
      <div>
        <h1>{t('nav.setup')}</h1>
        {nextStep && <p id="setup-next-step">{nextStep}</p>}
      </div>
      <Button variant="primary" disabled={blocked || working || (!canLaunch && !serverActive)}
        aria-describedby={nextStep ? 'setup-next-step' : undefined} onClick={start}>
        <PlayIcon />{t(serverActive ? (mode === 'server' ? 'setup.openServer' : 'setup.openPlay') : 'setup.launch')}
      </Button>
    </div>
    <div className="setup-grid">
      <CheckRows setup={setup} blocked={blocked} working={working} perform={perform} open={open} />
      <div className="setup-stack">
        {runtime?.online && <RuntimeSetup runtime={runtime} installing={installing} working={working}
          blocked={blocked} perform={perform} />}
        <section className="surface model" aria-labelledby="model-title">
          <div className="heading">
            <h2 id="model-title">{t('setup.model.title')}</h2>
            <StatusBadge tone={complete && !modelWorking ? 'ok' : 'info'} pulse={modelWorking}>
              {t(modelWorking ? (transferStages.has(progress?.stage) ? `transfer.${progress.stage}` : `setup.phase.${phase}`)
                : modelStatus)}
            </StatusBadge>
          </div>
          <p className="muted model-source">
            {setup?.bytes > 0 && <span>{gb(setup.bytes)}</span>}
            <a href={setup?.official || 'https://huggingface.co/LumineResearch/Lumine2'}
              target="_blank" rel="noreferrer">{t('setup.model.upstream')}</a>
          </p>
          {modelWorking && <TransferProgress label={t('setup.model.progress')} progress={progress} />}
          {complete && !working && <p className="model-path">{setup.model_path}</p>}
          <div className="actions">
            {modelWorking ? <Button disabled={blocked} onClick={() => perform('/api/setup/pause')}>
              {t(phase === 'downloading' ? 'setup.model.pause' : 'setup.model.cancelVerification')}
            </Button> : <>
              <Button disabled={blocked || working} onClick={() => open('import')}>{t('setup.model.import')}</Button>
              <Button disabled={blocked || working} onClick={() => perform('/api/setup/download')}>
                {t(downloadModelLabel)}
              </Button>
              {complete && <Button disabled={blocked || working}
                onClick={() => perform('/api/setup/verify')}>{t('setup.model.verify')}</Button>}
            </>}
          </div>
        </section>
        {setup?.note && <p className="result" role="status">{setup.note}</p>}
        {setup?.error && <p className="result error" role="alert">{setup.error}</p>}
      </div>
    </div>
  </>;
}

function Play({ snapshot, settings, setSettings, blocked, perform, runtimeNeeded, modelNeeded, showSetup, mode, open, openConnection }) {
  const t = useText();
  const server = snapshot?.server;
  const client = snapshot?.client;
  const lan = snapshot?.lan;
  const gpu = snapshot?.gpu;
  const offload = server?.health?.offload;
  const clientState = client?.state || 'idle';
  const waitingForGame = clientState === 'waiting_focus';
  const waitingForFrame = clientState === 'waiting_frame';
  const running = activeClientStates.has(clientState);
  const games = snapshot?.games || [];
  const selected = games.find(game => game.id === settings.game);
  const manualGame = selected?.window_required === true;
  const [windowScan, setWindowScan] = useState(0);
  const [windowChoices, setWindowChoices] = useState({ phase: 'loading', items: [] });
  const targetWindow = windowChoices.items.find(item => item.id === settings.windowTarget);
  useEffect(() => {
    if (!manualGame) return;
    const controller = new AbortController();
    setWindowChoices({ phase: 'loading', items: [] });
    read('/api/client/windows', AbortSignal.any([controller.signal, AbortSignal.timeout(8000)])).then(({ windows }) => {
      if (controller.signal.aborted) return;
      setWindowChoices({ phase: 'ready', items: windows });
      setSettings(previous => previous.windowTarget && !windows.some(item => item.id === previous.windowTarget)
        ? { ...previous, windowTarget: '' } : previous);
    }).catch(() => {
      if (!controller.signal.aborted) setWindowChoices({ phase: 'error', items: [] });
    });
    return () => controller.abort();
  }, [manualGame, windowScan, setSettings]);
  const remote = mode === 'client';
  const modelPending = server?.state === 'loading';
  const ready = server?.state === 'ready';
  const modelRunning = Boolean(server?.pid);
  const preparationNeeded = !modelRunning && (runtimeNeeded || modelNeeded);
  const modelAction = modelRunning ? 'server.stop'
    : preparationNeeded ? (runtimeNeeded ? 'server.prepareRuntime' : 'server.prepareModel') : 'server.start';
  function edit(changes) { setSettings(previous => ({ ...previous, ...changes })); }
  const targetReady = manualGame ? Boolean(targetWindow) : selected?.running;
  const canPlay = targetReady && (!manualGame || settings.instruction.trim()) && (remote ? lan?.found && !runtimeNeeded : ready);
  const showDiscovery = remote && (clientState === 'idle' || (clientState === 'stopped' && !lan?.found));
  const searching = showDiscovery && !runtimeNeeded && !lan?.found && lan?.searching;
  const needsSelection = !lan?.found && (lan?.count > 1 || Boolean(lan?.saved_device));
  const transport = lan?.transport === 'p2p'
    ? [t('play.transport.direct'), lan.link?.toUpperCase()].filter(Boolean).join(' · ')
    : lan?.transport === 'http' ? t('play.transport.http') : '';
  let clientStatus = t(`play.client.${clientState}`);
  if (showDiscovery) {
    clientStatus = t(runtimeNeeded ? 'play.client.prepare'
      : lan?.source === 'manual' ? (lan.found ? 'play.client.manualReady' : 'play.client.manualNeeded')
      : lan?.found ? 'play.client.found'
      : lan?.saved_device ? 'play.client.savedMissing'
      : needsSelection ? 'play.client.select'
      : searching ? 'play.client.searching' : 'play.client.missing');
  } else if (remote && running && transport) {
    clientStatus += ` · ${transport}`;
  }
  const clientOk = (running && !waitingForGame && !waitingForFrame) || (showDiscovery && !runtimeNeeded && lan?.found);
  const offloadStreaming = Boolean(offload && (offload.streaming || (offload.streamable > 0 && offload.promoted < offload.streamable)));
  const wddmSpillRisk = Boolean(offload && offload.wddm_spill_risk);
  const vramWarning = offloadStreaming
    ? t('server.vram.streaming') : wddmSpillRisk ? t('server.vram.spill') : '';
  const serverStatus = t(mode === 'server' && ready ? 'server.lanReady' : `server.${server?.state || 'stopped'}`);
  const serverHint = preparationNeeded ? t(runtimeNeeded ? 'server.needRuntime' : 'server.needModel')
    : server?.state === 'loading' ? t('server.warmup')
    : server?.state === 'error' ? server.detail
    : t('server.adaptive');
  const gameHint = clientState === 'countdown'
    ? t('play.hint.countdown', Math.max(1, Math.ceil(client.countdown_until - snapshot.now)))
    : waitingForGame ? t('play.hint.paused')
    : waitingForFrame ? t('play.hint.waitingFrame')
    : running ? t('play.hint.running')
    : manualGame && !targetWindow ? null
    : manualGame && !settings.instruction.trim() ? t('api.instructionRequired')
    : !targetReady ? (selected ? t('play.hint.openGame', gameTitle(t, selected.id)) : t('play.hint.openSelectedGame'))
    : remote && runtimeNeeded ? t('play.hint.clientNeeded')
    : remote && needsSelection ? t('play.hint.selectServer')
    : remote && !lan?.found ? t('play.hint.remoteNeeded')
    : !remote && !ready ? t('play.hint.localNeeded') : t('play.hint.start');
  return <>
    <div className="page-heading"><h1>{t(mode === 'server' ? 'nav.server' : 'nav.play')}</h1></div>
    <div className={mode === 'local' ? 'play-grid' : 'play-grid single'}>
      {mode !== 'server' && <section className="surface" aria-labelledby="game-title">
        <div className="heading">
          <h2 id="game-title">{t('play.task')}</h2>
          <StatusBadge live tone={clientState === 'error' ? 'fail' : clientOk ? 'ok' : 'info'}
            pulse={clientState === 'countdown' || waitingForFrame || searching}>{clientStatus}</StatusBadge>
        </div>
        <form onSubmit={event => {
          event.preventDefault();
          if (blocked || running || !canPlay) return;
          perform('/api/client/start', { game: settings.game, instruction: settings.instruction,
            ...(manualGame ? { window_target: targetWindow.id } : {}),
            start_delay: Number(settings.delay), log_overlay: settings.logOverlay });
        }}>
          <div className="fields">
            <div className="field"><span>{t('play.game')}</span><Select label={t('play.game')} value={settings.game} disabled={blocked || running}
              options={games.map(game => ({ value: game.id, label: gameTitle(t, game.id) }))}
              onChange={id => edit({ game: id, windowTarget: '', instruction: games.find(game => game.id === id).instruction })} /></div>
            <FormField className="field" label={t('play.countdown')}><TextField type="number" min={0} max={60} step={1}
              required value={settings.delay} disabled={blocked || running}
              onChange={event => edit({ delay: event.target.value })} /></FormField>
          </div>
          <MotionSwitch kind="panel" viewKey={manualGame ? 'window' : 'preset'}>
            {manualGame && <div className="field game-window">
              <span>{t('play.window')}</span>
              <div className="game-window-controls">
                <Select label={t('play.window')} value={targetWindow?.id ?? ''}
                  disabled={blocked || running || windowChoices.items.length === 0}
                  placeholder={t(windowChoices.phase === 'loading' ? 'play.windowLoading'
                    : windowChoices.phase === 'error' ? 'play.windowFailed'
                    : windowChoices.items.length ? 'play.windowChoose' : 'play.windowEmpty')}
                  options={windowChoices.items.map(item => ({ value: item.id, label: item.title, description: item.process }))}
                  onChange={windowTarget => edit({ windowTarget })} />
                <Button type="button" variant="subtle" disabled={blocked || running || windowChoices.phase === 'loading'}
                  onClick={() => setWindowScan(count => count + 1)}>{t('common.refresh')}</Button>
              </div>
            </div>}
          </MotionSwitch>
          <FormField className="field instruction" label={t('play.instruction')}><TextField multiline value={settings.instruction} maxLength={8000} rows={5}
            placeholder={t(manualGame ? 'play.otherInstructionExample' : 'play.instructionExample')} disabled={blocked || running}
            onChange={event => edit({ instruction: event.target.value })} /></FormField>
          <div className="overlay-option">
            <Checkbox label={t('play.overlay')} checked={settings.logOverlay}
              disabled={blocked || running} onChange={logOverlay => edit({ logOverlay })} />
          </div>
          <div className="actions">
            {running ? <Button type="button" onClick={() => perform('/api/client/stop')} disabled={blocked}><StopIcon />{t('common.stop')}</Button>
              : remote && runtimeNeeded ? <Button type="button" onClick={showSetup}>{t('play.prepareClient')}</Button>
              : <Button type="submit" variant="primary" disabled={blocked || !canPlay}><PlayIcon />{t('play.start')}</Button>}
            <Button type="button" variant="subtle" onClick={() => open('client-logs')}>{t('logs.client')}</Button>
            {remote && <Button type="button" variant="subtle" disabled={blocked} onClick={() => openConnection('client')}>
              {t('connection.title')}
            </Button>}
          </div>
        </form>
        {gameHint && <p className="muted" role="status">{gameHint}</p>}
        {clientState === 'error' && <p className="result error">{t('play.clientExit', client.exit_code)}</p>}
      </section>}
      {mode !== 'client' && <section className="surface" aria-labelledby="server-title">
        <div className="heading">
          <h2 id="server-title">{t('nav.server')}</h2>
          <StatusBadge live tone={ready ? 'ok' : server?.state === 'error' ? 'fail' : 'info'} pulse={modelPending}>{serverStatus}</StatusBadge>
        </div>
        <dl className="vram">
          <div><dt>{t('server.vram.total')}</dt><dd>{gpu ? `${vram(gpu.used_mb, gpu.memory_unit)} / ${vram(gpu.total_mb, gpu.memory_unit)}` : '—'}</dd></div>
          <div><dt>{t('server.vram.model')}</dt><dd>{offload ? vram(offload.reserved_mb, offload.memory_unit) : '—'}</dd></div>
          <div><dt>{t('server.vram.residency')}</dt><dd>{offload ? `${offload.promoted} / ${offload.streamable}` : '—'}</dd></div>
        </dl>
        {gpu && <progress className="vram-meter" aria-label={t('server.vram.usage')} max={gpu.total_mb} value={gpu.used_mb} />}
        {vramWarning && <p className="result warn" role="alert">{vramWarning}</p>}
        <form onSubmit={event => {
          event.preventDefault();
          if (blocked || modelRunning || preparationNeeded) return;
          perform('/api/server/start');
        }}>
          <div className="fields">
            <FormField className="field" label={t('connection.listenPort')}>
              <TextField readOnly value={String(server?.listen_port ?? snapshot?.settings.server_port ?? '')} />
            </FormField>
            <FormField className="field" label={t('connection.listenHost')}>
              <TextField readOnly value={server?.listen_host || ''} />
            </FormField>
          </div>
          <div className="actions">
            <Button type={modelRunning || preparationNeeded ? 'button' : 'submit'} disabled={blocked && !preparationNeeded}
              onClick={modelRunning ? () => perform('/api/server/stop') : preparationNeeded ? showSetup : undefined}>{t(modelAction)}</Button>
            <Button type="button" variant="subtle" onClick={() => open('server-logs')}>{t('logs.server')}</Button>
            <Button type="button" variant="subtle" disabled={blocked} onClick={() => openConnection('server')}>{t('connection.listen')}</Button>
          </div>
        </form>
        <p className="muted" role="status">{serverHint}</p>
      </section>}
    </div>
  </>;
}

function App() {
  const { locale, setLocale, t } = useLocale();
  const [setup, setSetup] = useState(null);
  const [snapshot, setSnapshot] = useState(null);
  const [view, setView] = useState('setup');
  const [dialog, setDialog] = useState(null);
  const [connection, setConnection] = useState(null);
  const [path, setPath] = useState('');
  const [busy, setBusy] = useState(false);
  const [offline, setOffline] = useState(false);
  const [error, setError] = useState(null);
  const [update, setUpdate] = useState({ phase: 'idle' });
  const [settings, setSettings] = useState({ game: '', instruction: '', delay: 5, logOverlay: false, windowTarget: '' });
  const firstSnapshot = useRef(true);
  const startAfterPreparation = useRef(null);
  const requestGeneration = useRef(0);
  const workspace = useRef(null);

  useLayoutEffect(() => {
    workspace.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    const host = window.chrome?.webview;
    const receive = ({ data }) => {
      if (typeof data === 'string') setPath(data);
      else if (data?.channel === 'release-update') setUpdate(data);
    };
    host?.addEventListener('message', receive);
    return () => host?.removeEventListener('message', receive);
  }, []);

  useEffect(() => {
    window.chrome?.webview?.postMessage('locale:changed');
  }, [locale]);

  useEffect(() => {
    let disposed = false;
    let timer;
    async function poll() {
      const generation = requestGeneration.current;
      try {
        const [next, nextSetup] = await Promise.all([
          read('/api/state', AbortSignal.timeout(18000)), read('/api/setup', AbortSignal.timeout(18000)),
        ]);
        if (disposed || generation !== requestGeneration.current) return;
        setOffline(false);
        setSnapshot(next);
        setSetup(nextSetup);
        if (next.settings.locale) setLocale(normalizeLocale(next.settings.locale));
        if (firstSnapshot.current) {
          firstSnapshot.current = false;
          const selected = next.games.find(game => game.id === next.settings.last_game)
            || next.games.find(game => game.id === next.default_game) || next.games[0];
          setSettings({ game: selected?.id || '', instruction: next.settings.last_instruction || selected?.instruction || '',
            delay: next.settings.start_delay,
            logOverlay: next.settings.log_overlay === true, windowTarget: '' });
          if (['ready', 'loading'].includes(next.server.state)
            || (next.settings.mode === 'client' && nextSetup.runtime?.state === 'ready')) setView('play');
        }
      } catch {
        if (!disposed && generation === requestGeneration.current) setOffline(true);
      } finally {
        if (!disposed) timer = setTimeout(poll, 1000);
      }
    }
    poll();
    return () => { disposed = true; clearTimeout(timer); };
  }, [setLocale]);

  async function perform(route, params) {
    if (busy) return;
    if (route === '/api/setup/pause') startAfterPreparation.current = null;
    requestGeneration.current += 1;
    setBusy(true);
    setError(null);
    try {
      const reply = await post(route, params);
      if (route === '/api/setup/browse') {
        if (reply.path) setPath(reply.path);
      } else if (route === '/api/mode' || route === '/api/locale') {
        const [next, nextSetup] = await Promise.all([read('/api/state'), read('/api/setup')]);
        setSnapshot(next);
        setSetup(nextSetup);
        if (next.settings.locale) setLocale(normalizeLocale(next.settings.locale));
      } else {
        const next = route.startsWith('/api/setup/') ? await read('/api/setup') : await read('/api/state');
        if (route.startsWith('/api/setup/')) setSetup(next);
        else setSnapshot(next);
      }
      return true;
    } catch (failure) {
      setError({ route, message: failure.message });
      return false;
    } finally {
      requestGeneration.current += 1;
      setBusy(false);
    }
  }

  async function prepareForStart(stage) {
    startAfterPreparation.current = stage;
    if (!await perform(stage === 'runtime' ? '/api/setup/runtime' : '/api/setup/download')) {
      startAfterPreparation.current = null;
    }
  }

  async function startServer() {
    if (await perform('/api/server/start')) setView('play');
  }

  useEffect(() => {
    const waitingFor = startAfterPreparation.current;
    if (!waitingFor || !setup || setupPhases.has(setup.phase) || busy) return;
    if (setup.phase !== 'idle' || setup.checks.some(row => row.level === 'fail')) {
      startAfterPreparation.current = null;
      return;
    }
    if ((waitingFor === 'runtime' && setup.runtime?.state !== 'ready')
      || (waitingFor === 'model' && setup.model.state !== 'ok')) return;
    startAfterPreparation.current = null;
    if (setup.model.state === 'ok') void startServer();
    else void prepareForStart('model');
  }, [setup, busy]);

  async function launch() {
    if (['ready', 'loading'].includes(snapshot?.server.state)) { setView('play'); return; }
    if (setup?.runtime?.state === 'needed') setDialog('prepare-runtime');
    else if (setup?.model.state !== 'ok') setDialog('download');
    else await startServer();
  }

  function openConnection(kind) {
    if (!snapshot) return;
    setConnection({ kind, initial: snapshot.settings, returnTo: dialog === 'settings' ? 'settings' : null });
    setDialog('connection');
  }

  async function refreshConnection() {
    requestGeneration.current += 1;
    setSnapshot(await read('/api/state'));
  }

  const blocked = !snapshot || offline || busy;
  const mode = snapshot?.settings.mode || 'local';
  const productName = t('app.name');
  const tabs = [
    { id: 'setup', name: t('nav.setup'), icon: <SettingsIcon /> },
    { id: 'play', name: t(mode === 'server' ? 'nav.server' : 'nav.play'), icon: <PlayIcon /> },
  ];
  const runModes = ['local', 'server', 'client'].map(id => ({ id, name: t(`settings.mode.${id}`) }));
  const serverRunning = Boolean(snapshot?.server?.pid);
  const clientRunning = activeClientStates.has(snapshot?.client?.state);
  const modeLocked = !snapshot || offline || serverRunning || clientRunning
    || (setup?.phase !== 'checking' && setupPhases.has(setup?.phase));
  const runtimeNeeded = setup?.runtime?.state === 'needed';
  const modelNeeded = setup?.model.state !== 'ok';
  const host = window.chrome?.webview;
  const installing = update.phase === 'installing';
  const updating = installing || ['checking', 'downloading'].includes(update.phase);
  const updateReady = update.phase === 'ready';
  const logTitle = logTitles[dialog] && t(logTitles[dialog]);
  const modeError = error?.route === '/api/mode' ? error.message : '';
  const localeError = error?.route === '/api/locale' ? error.message : '';
  return <div ref={workspace} className="workspace" tabIndex={-1}>
    <div className="workspace-page">
      <header className="workspace-header">
        <div className="brand">
          <img src={brandIconUrl} alt="" width="28" height="28" />
          <div className="brand-label">
            <span>{productName}</span>
            {snapshot?.version && <small className="brand-version">v{snapshot.version}</small>}
          </div>
        </div>
        <SlidingTabs items={tabs} value={view} onChange={setView} ariaLabel={t('app.panel', productName)} />
        <Button type="button" variant="subtle" className="workspace-settings" onClick={() => setDialog('settings')}>
          <SettingsIcon />{t('settings.title')}
        </Button>
      </header>
      <main>
        {error && !modeError && !localeError && <div className="notice error" role="alert">{error.message}</div>}
        {offline && <div className="notice error" role="alert">{t('app.offline', productName)}</div>}
        <MotionSwitch viewKey={view}>
          {view === 'setup'
            ? <Setup setup={setup} server={snapshot?.server} blocked={blocked} perform={perform}
              open={setDialog} start={launch} mode={mode} showPlay={() => setView('play')} />
            : <Play key={mode} snapshot={snapshot} settings={settings} setSettings={setSettings} blocked={blocked} perform={perform}
              runtimeNeeded={runtimeNeeded} modelNeeded={modelNeeded} showSetup={() => setView('setup')} mode={mode} open={setDialog}
              openConnection={openConnection} />}
        </MotionSwitch>
      </main>
    </div>
    <footer className="workspace-credit">
      made by <a href="https://github.com/zaodonganqi" target="_blank" rel="noreferrer">躁动的氨气</a>
    </footer>
    <Dialog className="log-dialog" open={Boolean(logTitle)} title={logTitle || ''} onClose={() => setDialog(null)}
      footer={<>
        {dialog === 'setup-logs' && <Button type="button" variant="subtle" disabled={blocked} onClick={() => perform('/api/setup/logs')}>
          {t('logs.openFolder')}
        </Button>}
        <Button type="button" onClick={() => setDialog(null)}>{t('common.close')}</Button>
      </>}>
      {logTitle && <LogView key={dialog} stream={dialog.replace('-logs', '')} title={logTitle} />}
    </Dialog>
    <Dialog compact className="settings-dialog" open={dialog === 'settings'} title={t('settings.title')} onClose={() => setDialog(null)}>
      <div className="settings-row settings-language-row">
        <h2>{t('settings.language')}</h2>
        <div className="settings-language-select" onKeyDown={event => {
          if (event.key === 'Escape' && event.target.matches('[aria-expanded="true"]')) event.stopPropagation();
        }}>
          <Select label={t('settings.language')} value={locale} options={languageOptions} disabled={blocked}
            onChange={nextLocale => {
              if (nextLocale !== locale) void perform('/api/locale', { locale: nextLocale });
            }} />
        </div>
      </div>
      {localeError && <p className="result error" role="alert">{localeError}</p>}
      <fieldset className="run-mode" aria-labelledby="run-mode-title" disabled={modeLocked}>
        <div className="settings-row">
          <h2 id="run-mode-title">{t('settings.mode')}</h2>
          <SlidingTabs items={runModes} value={mode} ariaLabel={t('settings.mode')} onChange={nextMode => {
            if (busy || modeLocked || mode === nextMode) return;
            startAfterPreparation.current = null;
            void perform('/api/mode', { mode: nextMode });
          }} />
        </div>
        {modeError && <p className="result error" role="alert">{modeError}</p>}
      </fieldset>
      <div className="settings-row settings-model-row">
        <h2>{t('settings.model')}</h2>
        <Button type="button" onClick={() => setDialog('model-settings')}>{t('common.edit')}</Button>
      </div>
      <div className="settings-row settings-connection-row">
        <h2>{t('settings.server')}</h2>
        <Button type="button" disabled={blocked} onClick={() => openConnection('server')}>{t('common.edit')}</Button>
      </div>
      <div className="settings-row settings-connection-row">
        <h2>{t('settings.client')}</h2>
        <Button type="button" disabled={blocked} onClick={() => openConnection('client')}>{t('common.edit')}</Button>
      </div>
      <section className="update-settings" aria-labelledby="software-update-title">
        <div className="settings-row">
          <div className="update-summary">
            <h2 id="software-update-title">{t('update.title')}</h2>
            {snapshot?.version && <p className="muted">{t('update.currentVersion', snapshot.version)}</p>}
          </div>
          <Button type="button" variant="primary" disabled={!host || updating} onClick={() => {
            if (updateReady) host.postMessage('update:install');
            else {
              setUpdate({ phase: 'checking', detailKey: 'update.checking' });
              host.postMessage('update:check');
            }
          }}>{t(updateReady ? 'update.install' : installing ? 'transfer.installing' : 'update.check')}</Button>
        </div>
        {update.version && <p>{t('update.version', update.version)}</p>}
        <p role="status" className={update.phase === 'error' ? 'error' : 'muted'}>
          {update.detailKey ? t(update.detailKey, update.detail) : update.detail}
        </p>
        {update.phase === 'downloading' && update.total > 0 && <>
          <progress aria-label={t('update.progress')} max={update.total} value={boundedProgress(update.done, update.total)} />
          <small className="muted">{formatSize(update.done)} / {formatSize(update.total)}</small>
        </>}
      </section>
    </Dialog>
    <ModelSettingsDialog open={dialog === 'model-settings'} onClose={() => setDialog('settings')} read={read} post={post} />
    <ConnectionSettingsDialog open={dialog === 'connection'} connection={connection}
      locked={connection?.kind === 'server' ? serverRunning : clientRunning}
      onClose={() => setDialog(connection?.returnTo ?? null)} onSaved={refreshConnection} read={read} post={post} />
    <ConfirmDialog open={dialog === 'prepare-runtime'} title={t('setup.confirm.title')}
      confirmLabel={t('setup.confirm.start')} onClose={() => setDialog(null)} onConfirm={() => {
      setDialog(null);
      void prepareForStart('runtime');
    }}>
      <p>{setup?.runtime?.download_bytes ? t('setup.confirm.dependencySize', gb(setup.runtime.download_bytes))
        : t('setup.confirm.dependencies')}</p>
      {setup?.model.state !== 'ok' && <p>{t('setup.confirm.modelAfterRuntime', gb(setup?.bytes || 0))}</p>}
    </ConfirmDialog>
    <ConfirmDialog open={dialog === 'download'} title={t('setup.confirm.downloadTitle')}
      confirmLabel={t('setup.confirm.start')} onClose={() => setDialog(null)} onConfirm={() => {
      setDialog(null);
      void prepareForStart('model');
    }}><p>{t('setup.confirm.downloadDetail', gb(setup?.bytes || 0))}</p></ConfirmDialog>
    <Dialog compact open={dialog === 'import'} title={t('setup.import.title')} onClose={() => setDialog(null)}
      footer={<>
        <Button type="button" variant="subtle" onClick={() => setDialog(null)}>{t('common.cancel')}</Button>
        <Button type="submit" form="import-model" variant="primary" disabled={!path.trim() || blocked}>
          {t('setup.import.confirm')}
        </Button>
      </>}>
      <p>{t('setup.import.detail')}</p>
      <form id="import-model" className="import-path" onSubmit={event => {
        event.preventDefault();
        if (blocked || !path.trim()) return;
        setDialog(null);
        void perform('/api/setup/import', { path: path.trim() });
      }}>
        <TextField aria-label={t('setup.import.path')} value={path} placeholder={t('setup.import.example')}
          onChange={event => setPath(event.target.value)} />
        <Button type="button" disabled={blocked} onClick={() => {
          if (window.chrome?.webview) window.chrome.webview.postMessage('browse');
          else void perform('/api/setup/browse');
        }}>{t('setup.import.browse')}</Button>
      </form>
    </Dialog>
  </div>;
}

const query = new URLSearchParams(window.location.search);
const overlay = query.get('view') === 'game-overlay';
if (overlay) document.documentElement.dataset.gameOverlay = '';
const initialLocale = overlay ? query.get('locale') : document.documentElement.lang;
createRoot(document.getElementById('root')).render(
  <LocaleProvider initialLocale={initialLocale}>{overlay ? <GameOverlay /> : <App />}</LocaleProvider>,
);
