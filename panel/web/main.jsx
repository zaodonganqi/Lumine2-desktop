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
import './app.css';

const productName = 'Lumine 2 一键包';
const brandIconUrl = new URL(brandIcon, import.meta.url).href;
const protocol = 'lumine2-windows-panel/1';
const gameTitles = {
  genshin_impact_cn: '原神（国服）', genshin_impact_en: '原神（国际服）',
  cyberpunk_2077_cn: '赛博朋克 2077（中文）', cyberpunk_2077_en: 'Cyberpunk 2077（English）',
  spider_man_2_cn: '漫威蜘蛛侠 2（中文）', spider_man_2_en: 'Marvel’s Spider-Man 2（English）',
};
const labels = { info: '提示', warn: '注意', fail: '需处理' };
const checkPriority = { fail: 0, warn: 1, info: 2 };
const setupLabels = {
  checking: '检查环境中', preparing_runtime: '准备推理环境中', downloading: '下载和校验中',
  verifying: '校验模型中', importing: '校验并导入中',
};
const transferLabels = { downloading: '下载中', installing: '安装中', verifying: '校验中' };
const serverLabels = { ready: '就绪', loading: '加载中', stopped: '未启动', error: '启动失败' };
const clientLabels = { idle: '待开始', countdown: '倒计时', waiting_focus: '等待游戏', running: '运行中', stopped: '已停止', error: '异常退出' };
const logTitles = { 'setup-logs': '环境日志', 'client-logs': '客户端日志', 'server-logs': '模型服务日志' };
const tabs = [
  { id: 'setup', name: '环境与模型', icon: <SettingsIcon /> },
  { id: 'play', name: '游戏控制', icon: <PlayIcon /> },
];
const serverTabs = [tabs[0], { ...tabs[1], name: '模型服务' }];
const runModes = [
  { id: 'local', name: '本机一体' },
  { id: 'server', name: '服务端' },
  { id: 'client', name: '客户端' },
];
const gb = size => `${(size / 1e9).toFixed(1)} GB`;
const vram = (size, unit) => Number.isFinite(size) ? formatSize(size * (unit === 'MB' ? 1e6 : 2 ** 20)) : '—';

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
  if (!reply.ok) throw new Error('控制面板连接中断');
  return reply.json();
}

async function post(path, body = {}) {
  const reply = await fetch(path, { method: 'POST', body: JSON.stringify(body), headers: {
    'Content-Type': 'application/json', 'X-Lumine2-Panel': protocol,
  } });
  const result = await reply.json();
  if (!reply.ok || !result.ok) throw new Error(result.error || '操作失败');
  return result;
}

function StatusBadge({ tone = 'info', pulse = false, live = false, children }) {
  return <span className="badge" data-tone={tone} data-pulse={pulse} role={live ? 'status' : undefined}>{children}</span>;
}

function FileTransferProgress({ file, stage }) {
  const fileStage = file.stage || stage;
  const value = boundedProgress(file.done, file.total);
  return <li className="file-transfer">
    <div className="file-transfer-label">
      <span className="file-transfer-name">{file.name}</span>
      {transferLabels[fileStage] && <span className="muted">{transferLabels[fileStage]}</span>}
    </div>
    {fileStage === 'downloading' && <>
      {value !== undefined && <p className="file-transfer-size">{formatSize(value)} / {formatSize(file.total)}</p>}
      <progress className="transfer-track" aria-label={file.name + '的下载进度'}
        value={value} max={value === undefined ? 1 : file.total} />
    </>}
  </li>;
}

function TransferProgress({ label, progress, detail }) {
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
        {measured && <span>{unit === 'files' ? (value + ' / ' + total + ' 个文件')
          : (formatSize(value) + ' / ' + formatSize(total))}</span>}
        {speed && <span className="muted">{formatSize(rate)}/s</span>}
      </div>
      {measured && <strong>{percent}%</strong>}
    </div>}
    <progress className="transfer-track" aria-label={label} value={value} max={measured ? total : 1} />
    {files.length > 0 ? <ul className="file-transfers" aria-label="正在处理的文件">
      {files.map(file => <FileTransferProgress key={file.name} file={file} stage={stage} />)}
    </ul> : (name || (!measured ? detail : '')) && <p className="transfer-detail muted">{name || detail}</p>}
  </div>;
}

function CheckList({ rows }) {
  return <ul>
    {rows.map(row => <li key={row.key}>
      <details open={row.level === 'fail' || undefined}>
        <summary>
          <span>{row.title}</span>
          {row.level !== 'ok' && <StatusBadge tone={row.level}>{labels[row.level]}</StatusBadge>}
        </summary>
        <div className="check-detail">
          {row.detail && <p>{row.detail}</p>}
          {row.fix && <p>{row.fix}</p>}
          {row.links.map(([label, url]) => <a href={url} key={url} target="_blank" rel="noreferrer">{label}</a>)}
          {!row.detail && !row.fix && !row.links.length && <p>当前设置可以使用。</p>}
        </div>
      </details>
    </li>)}
  </ul>;
}

function CheckRows({ setup, blocked, working, perform, open }) {
  const rows = setup?.checks || [];
  const attention = rows.filter(row => row.level !== 'ok')
    .sort((a, b) => checkPriority[a.level] - checkPriority[b.level]);
  const passed = rows.filter(row => row.level === 'ok');
  return <section className="surface checks" aria-labelledby="checks-title">
    <div className="heading">
      <h2 id="checks-title">环境检测</h2>
      {setup?.phase === 'checking' && <StatusBadge pulse>检查中</StatusBadge>}
    </div>
    {!rows.length && <div className="empty" role="status">
      {setup?.error ? '环境检测未完成，可重新检测。' : '正在检查 Windows 运行环境…'}
    </div>}
    {attention.length > 0 && <CheckList rows={attention} />}
    {passed.length > 0 && <details className="passed-checks">
      <summary>已通过 {passed.length} 项</summary>
      <div><CheckList rows={passed} /></div>
    </details>}
    <div className="actions check-actions">
      <Button variant="subtle" disabled={blocked || working}
        onClick={() => perform('/api/setup/check')}>重新检测</Button>
      <Button variant="subtle" disabled={blocked} onClick={() => open('setup-logs')}>环境日志</Button>
    </div>
  </section>;
}

function RuntimeSetup({ runtime, installing, working, blocked, perform, clientOnly }) {
  const ready = runtime.state === 'ready';
  const progress = runtime.progress;
  const title = clientOnly ? '客户端环境' : '推理环境';
  return <section className="surface" aria-labelledby="runtime-title">
    <div className={ready && !installing ? 'heading heading-compact' : 'heading'}>
      <h2 id="runtime-title">{title}</h2>
      <StatusBadge tone={ready ? 'ok' : 'info'} pulse={installing}>
        {installing ? transferLabels[progress?.stage] || '正在准备' : ready ? '已就绪' : '待下载'}
      </StatusBadge>
    </div>
    {installing ? <>
      <TransferProgress label={title + '进度'} progress={progress} />
      <div className="actions"><Button disabled={blocked} onClick={() => perform('/api/setup/pause')}>取消准备</Button></div>
    </> : !ready && <>
      <p className="muted">首次使用需下载{title}{runtime.download_bytes > 0 ? `，约 ${formatSize(runtime.download_bytes)}` : ''}。</p>
      <div className="actions">
        <Button disabled={blocked || working} onClick={() => perform('/api/setup/runtime')}>安装{title}</Button>
      </div>
    </>}
  </section>;
}

function Setup({ setup, server, blocked, perform, open, start, mode, showPlay }) {
  const phase = setup?.phase;
  const working = !!setupLabels[phase];
  const progress = setup?.progress;
  const installing = phase === 'preparing_runtime';
  const modelWorking = working && phase !== 'checking' && !installing;
  const runtime = setup?.runtime;
  if (mode === 'client') return <>
    <div className="page-heading"><h1>准备客户端</h1>
      <Button variant="primary" disabled={blocked || runtime?.state !== 'ready'} onClick={showPlay}>
        <PlayIcon />打开游戏控制
      </Button>
    </div>
    {runtime?.online && <RuntimeSetup runtime={runtime} installing={installing} working={working}
      blocked={blocked} perform={perform} clientOnly />}
    <Button type="button" variant="subtle" className="log-trigger" disabled={blocked}
      onClick={() => open('setup-logs')}>环境日志</Button>
    {setup?.note && <p className="result" role="status">{setup.note}</p>}
    {setup?.error && <p className="result error" role="alert">{setup.error}</p>}
  </>;
  const complete = setup?.model.state === 'ok';
  const failedCheck = setup?.checks.find(row => row.level === 'fail');
  const canLaunch = setup?.checks.length && !failedCheck;
  const canResume = setup?.model.state === 'partial';
  const modelStatus = complete ? '文件齐全' : canResume ? '可续传' : '待下载';
  const downloadModelLabel = complete ? '检查并修复' : canResume ? '继续下载' : '下载模型';
  const serverActive = ['ready', 'loading'].includes(server?.state);
  let nextStep;
  if (!serverActive && failedCheck) nextStep = '请先处理环境检测中标为「需处理」的项目。';
  else if (!serverActive && !complete && setup?.checks.length && !working) {
    nextStep = '已有模型文件时，可先导入模型，再一键启动。';
  }
  return <>
    <div className="page-heading">
      <div>
        <h1>环境与模型</h1>
        {nextStep && <p id="setup-next-step">{nextStep}</p>}
      </div>
      <Button variant="primary" disabled={blocked || working || (!canLaunch && !serverActive)}
        aria-describedby={nextStep ? 'setup-next-step' : undefined} onClick={start}>
        <PlayIcon />{serverActive ? (mode === 'server' ? '打开模型服务' : '打开游戏控制') : '一键启动'}
      </Button>
    </div>
    <div className="setup-grid">
      <CheckRows setup={setup} blocked={blocked} working={working} perform={perform} open={open} />
      <div className="setup-stack">
        {runtime?.online && <RuntimeSetup runtime={runtime} installing={installing} working={working}
          blocked={blocked} perform={perform} />}
        <section className="surface model" aria-labelledby="model-title">
          <div className="heading">
            <h2 id="model-title">Lumine 2 模型</h2>
            <StatusBadge tone={complete && !modelWorking ? 'ok' : 'info'} pulse={modelWorking}>
              {modelWorking ? transferLabels[progress?.stage] || setupLabels[phase] : modelStatus}
            </StatusBadge>
          </div>
          <p className="muted model-source">
            {setup?.bytes > 0 && <span>{gb(setup.bytes)}</span>}
            <a href={setup?.official || 'https://huggingface.co/LumineResearch/Lumine2'}
              target="_blank" rel="noreferrer">Hugging Face 官方下载</a>
          </p>
          {modelWorking && <TransferProgress label="模型文件进度" progress={progress} />}
          {complete && !working && <p className="model-path">{setup.model_path}</p>}
          <div className="actions">
            {modelWorking ? <Button disabled={blocked} onClick={() => perform('/api/setup/pause')}>
              {phase === 'downloading' ? '暂停准备' : '取消校验'}
            </Button> : <>
              <Button disabled={blocked || working} onClick={() => open('import')}>导入模型</Button>
              <Button disabled={blocked || working} onClick={() => perform('/api/setup/download')}>
                {downloadModelLabel}
              </Button>
              {complete && <Button disabled={blocked || working}
                onClick={() => perform('/api/setup/verify')}>校验文件</Button>}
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
  const server = snapshot?.server;
  const client = snapshot?.client;
  const lan = snapshot?.lan;
  const gpu = snapshot?.gpu;
  const offload = server?.health?.offload;
  const clientState = client?.state || 'idle';
  const waitingForGame = clientState === 'waiting_focus';
  const running = waitingForGame || ['running', 'countdown'].includes(clientState);
  const games = snapshot?.games || [];
  const selected = games.find(game => game.id === settings.game);
  const remote = mode === 'client';
  const modelPending = server?.state === 'loading';
  const ready = server?.state === 'ready';
  const modelRunning = Boolean(server?.pid);
  const preparationNeeded = !modelRunning && (runtimeNeeded || modelNeeded);
  const modelAction = modelRunning ? '停止模型'
    : preparationNeeded ? (runtimeNeeded ? '去准备环境' : '去准备模型') : '启动模型';
  function edit(changes) { setSettings(previous => ({ ...previous, ...changes })); }
  const canPlay = selected?.running && (remote ? lan?.found && !runtimeNeeded : ready);
  const showDiscovery = remote && (clientState === 'idle' || (clientState === 'stopped' && !lan?.found));
  const searching = showDiscovery && !runtimeNeeded && !lan?.found && lan?.searching;
  const needsSelection = !lan?.found && (lan?.count > 1 || Boolean(lan?.saved_device));
  const transport = lan?.transport === 'p2p' ? `P2P 直连${lan.link ? ` · ${lan.link.toUpperCase()}` : ''}`
    : lan?.transport === 'http' ? '局域网 HTTP' : '';
  let clientStatus = clientLabels[clientState] || clientLabels.idle;
  if (showDiscovery) {
    clientStatus = runtimeNeeded ? '待准备客户端'
      : lan?.source === 'manual' ? (lan.found ? '已填写服务端地址' : '待填写服务端地址')
      : lan?.found ? '已找到服务端'
      : lan?.saved_device ? '所选服务端暂未发现'
      : needsSelection ? '请选择服务端'
      : searching ? '正在寻找服务端' : '未发现服务端';
  } else if (remote && running && transport) {
    clientStatus += ` · ${transport}`;
  }
  const clientOk = (running && !waitingForGame) || (showDiscovery && !runtimeNeeded && lan?.found);
  const offloadStreaming = Boolean(offload && (offload.streaming || (offload.streamable > 0 && offload.promoted < offload.streamable)));
  const wddmSpillRisk = Boolean(offload && offload.wddm_spill_risk);
  const vramWarning = offloadStreaming
    ? '当前处于显存不足的 Offload 流式卸载模式（已自动关闭 CUDA Graph），无法满足 200ms 实时动作响应。建议调低游戏画质/贴图质量或缩小上下文长度。'
    : wddmSpillRisk
      ? '当前显卡可用显存紧张，可能触发 Windows WDDM 共享内存换页导致严重延迟抖动。建议调低游戏贴图质量、关闭占显存的后台程序，或缩小上下文长度。'
      : '';
  const serverStatus = mode === 'server' && ready ? '局域网服务已就绪' : serverLabels[server?.state] || '未启动';
  const serverHint = preparationNeeded ? (runtimeNeeded ? '首次使用需先准备推理环境。' : '导入或下载模型后可启动。')
    : server?.state === 'loading' ? '正在加载权重和预热内核。首次启动可能需要几分钟。'
    : server?.state === 'error' ? server.detail
    : '模型会根据空闲显存调整驻留。参数下次启动生效。';
  const gameHint = clientState === 'countdown' ? `还有 ${Math.max(1, Math.ceil(client.countdown_until - snapshot.now))} 秒，请切回游戏。`
    : waitingForGame ? '输入已暂停。切回游戏继续，或在这里停止任务。'
    : running ? '运行中可按 Ctrl+F12 停止。'
    : !selected?.running ? `请先打开${selected ? `「${gameTitles[selected.id] || selected.id}」` : '所选游戏'}并进入可操作场景。`
    : remote && runtimeNeeded ? '客户端环境尚未就绪。'
    : remote && needsSelection ? '请在连接设置里选择服务端。'
    : remote && !lan?.found ? '请在 GPU 电脑上启动模型服务，再到连接设置中刷新。'
    : !remote && !ready ? '模型服务就绪后可以开始。' : '开始后请在倒计时内切回游戏。';
  return <>
    <div className="page-heading"><h1>{mode === 'server' ? '模型服务' : '游戏控制'}</h1></div>
    <div className={mode === 'local' ? 'play-grid' : 'play-grid single'}>
      {mode !== 'server' && <section className="surface" aria-labelledby="game-title">
        <div className="heading">
          <h2 id="game-title">游戏任务</h2>
          <StatusBadge live tone={clientState === 'error' ? 'fail' : clientOk ? 'ok' : 'info'}
            pulse={clientState === 'countdown' || searching}>{clientStatus}</StatusBadge>
        </div>
        <form onSubmit={event => {
          event.preventDefault();
          if (blocked || running || !canPlay) return;
          perform('/api/client/start', { game: settings.game, instruction: settings.instruction,
            start_delay: Number(settings.delay), log_overlay: settings.logOverlay });
        }}>
          <div className="fields">
            <div className="field"><span>游戏</span><Select label="游戏" value={settings.game} disabled={blocked || running}
              options={games.map(game => ({ value: game.id, label: gameTitles[game.id] || game.id }))}
              onChange={id => edit({ game: id, instruction: games.find(game => game.id === id).instruction })} /></div>
            <FormField className="field" label="倒计时（秒）"><TextField type="number" min={0} max={60} step={1}
              required value={settings.delay} disabled={blocked || running}
              onChange={event => edit({ delay: event.target.value })} /></FormField>
          </div>
          <FormField className="field instruction" label="任务指令"><TextField multiline value={settings.instruction} maxLength={8000} rows={5}
            placeholder="例如：走到前面发光的传送锚点，到了就停下" disabled={blocked || running}
            onChange={event => edit({ instruction: event.target.value })} /></FormField>
          <div className="overlay-option">
            <Checkbox label="在游戏画面上显示客户端日志" checked={settings.logOverlay}
              disabled={blocked || running} onChange={logOverlay => edit({ logOverlay })} />
          </div>
          <div className="actions">
            {running ? <Button type="button" onClick={() => perform('/api/client/stop')} disabled={blocked}><StopIcon />停止</Button>
              : remote && runtimeNeeded ? <Button type="button" onClick={showSetup}>去准备客户端环境</Button>
              : <Button type="submit" variant="primary" disabled={blocked || !canPlay}><PlayIcon />开始</Button>}
            <Button type="button" variant="subtle" onClick={() => open('client-logs')}>客户端日志</Button>
            {remote && <Button type="button" variant="subtle" disabled={blocked} onClick={() => openConnection('client')}>连接设置</Button>}
          </div>
        </form>
        <p className="muted" role="status">{gameHint}</p>
        {clientState === 'error' && <p className="result error">客户端退出代码 {client.exit_code}。</p>}
      </section>}
      {mode !== 'client' && <section className="surface" aria-labelledby="server-title">
        <div className="heading">
          <h2 id="server-title">模型服务</h2>
          <StatusBadge live tone={ready ? 'ok' : server?.state === 'error' ? 'fail' : 'info'} pulse={modelPending}>{serverStatus}</StatusBadge>
        </div>
        <dl className="vram">
          <div><dt>显卡总体</dt><dd>{gpu ? `${vram(gpu.used_mb, gpu.memory_unit)} / ${vram(gpu.total_mb, gpu.memory_unit)}` : '—'}</dd></div>
          <div><dt>模型显存</dt><dd>{offload ? vram(offload.reserved_mb, offload.memory_unit) : '—'}</dd></div>
          <div><dt>显卡驻留单元</dt><dd>{offload ? `${offload.promoted} / ${offload.streamable}` : '—'}</dd></div>
        </dl>
        {gpu && <progress className="vram-meter" aria-label="显卡显存使用量" max={gpu.total_mb} value={gpu.used_mb} />}
        {vramWarning && <p className="result warn" role="alert">{vramWarning}</p>}
        <form onSubmit={event => {
          event.preventDefault();
          if (blocked || modelRunning || preparationNeeded) return;
          perform('/api/server/start');
        }}>
          <div className="fields">
            <FormField className="field" label="监听端口">
              <TextField readOnly value={String(server?.listen_port ?? snapshot?.settings.server_port ?? '')} />
            </FormField>
            <FormField className="field" label="监听地址">
              <TextField readOnly value={server?.listen_host || ''} />
            </FormField>
          </div>
          <div className="actions">
            <Button type={modelRunning || preparationNeeded ? 'button' : 'submit'} disabled={blocked && !preparationNeeded}
              onClick={modelRunning ? () => perform('/api/server/stop') : preparationNeeded ? showSetup : undefined}>{modelAction}</Button>
            <Button type="button" variant="subtle" onClick={() => open('server-logs')}>模型服务日志</Button>
            <Button type="button" variant="subtle" disabled={blocked} onClick={() => openConnection('server')}>监听设置</Button>
          </div>
        </form>
        <p className="muted" role="status">{serverHint}</p>
      </section>}
    </div>
  </>;
}

function App() {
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
  const [settings, setSettings] = useState({ game: '', instruction: '', delay: 5, logOverlay: false });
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
        if (firstSnapshot.current) {
          firstSnapshot.current = false;
          const selected = next.games.find(game => game.id === next.settings.last_game)
            || next.games.find(game => game.id === next.default_game) || next.games[0];
          setSettings({ game: selected?.id || '', instruction: next.settings.last_instruction || selected?.instruction || '',
            delay: next.settings.start_delay,
            logOverlay: next.settings.log_overlay === true });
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
  }, []);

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
      } else if (route === '/api/mode') {
        const [next, nextSetup] = await Promise.all([read('/api/state'), read('/api/setup')]);
        setSnapshot(next);
        setSetup(nextSetup);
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
    if (!waitingFor || !setup || setupLabels[setup.phase] || busy) return;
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
  const serverRunning = Boolean(snapshot?.server?.pid);
  const clientRunning = ['running', 'waiting_focus', 'countdown'].includes(snapshot?.client?.state);
  const modeLocked = !snapshot || offline || serverRunning || clientRunning
    || (setup?.phase !== 'checking' && Boolean(setupLabels[setup?.phase]));
  const runtimeNeeded = setup?.runtime?.state === 'needed';
  const modelNeeded = setup?.model.state !== 'ok';
  const host = window.chrome?.webview;
  const installing = update.phase === 'installing';
  const updating = installing || ['checking', 'downloading'].includes(update.phase);
  const updateReady = update.phase === 'ready';
  const logTitle = logTitles[dialog];
  const modeError = error?.route === '/api/mode' ? error.message : '';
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
        <SlidingTabs items={mode === 'server' ? serverTabs : tabs}
          value={view} onChange={setView} ariaLabel={productName + '面板'} />
        <Button type="button" variant="subtle" className="workspace-settings" onClick={() => setDialog('settings')}>
          <SettingsIcon />设置
        </Button>
      </header>
      <main>
        {error && !modeError && <div className="notice error" role="alert">{error.message}</div>}
        {offline && <div className="notice error" role="alert">面板连接中断。请重新打开「{productName}.exe」。</div>}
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
          打开日志目录
        </Button>}
        <Button type="button" onClick={() => setDialog(null)}>关闭</Button>
      </>}>
      {logTitle && <LogView key={dialog} stream={dialog.replace('-logs', '')} title={logTitle} />}
    </Dialog>
    <Dialog compact className="settings-dialog" open={dialog === 'settings'} title="设置" onClose={() => setDialog(null)}>
      <fieldset className="run-mode" aria-labelledby="run-mode-title" disabled={modeLocked}>
        <div className="settings-row">
          <h2 id="run-mode-title">运行模式</h2>
          <SlidingTabs items={runModes} value={mode} ariaLabel="运行模式" onChange={nextMode => {
            if (busy || modeLocked || mode === nextMode) return;
            startAfterPreparation.current = null;
            void perform('/api/mode', { mode: nextMode });
          }} />
        </div>
        {modeError && <p className="result error" role="alert">{modeError}</p>}
      </fieldset>
      <div className="settings-row settings-model-row">
        <h2>模型设置</h2>
        <Button type="button" onClick={() => setDialog('model-settings')}>编辑</Button>
      </div>
      <div className="settings-row settings-connection-row">
        <h2>服务端配置</h2>
        <Button type="button" disabled={blocked} onClick={() => openConnection('server')}>编辑</Button>
      </div>
      <div className="settings-row settings-connection-row">
        <h2>客户端配置</h2>
        <Button type="button" disabled={blocked} onClick={() => openConnection('client')}>编辑</Button>
      </div>
      <section className="update-settings" aria-labelledby="software-update-title">
        <div className="settings-row">
          <div className="update-summary">
            <h2 id="software-update-title">软件更新</h2>
            {snapshot?.version && <p className="muted">当前版本 v{snapshot.version}</p>}
          </div>
          <Button type="button" variant="primary" disabled={!host || updating} onClick={() => {
            if (updateReady) host.postMessage('update:install');
            else {
              setUpdate({ phase: 'checking', detail: '正在检查 GitHub Release…' });
              host.postMessage('update:check');
            }
          }}>{updateReady ? '安装并重启' : installing ? '安装中' : '检查更新'}</Button>
        </div>
        {update.version && <p>更新版本 v{update.version}</p>}
        <p role="status" className={update.phase === 'error' ? 'error' : 'muted'}>{update.detail}</p>
        {update.phase === 'downloading' && update.total > 0 && <>
          <progress aria-label="安装包下载进度" max={update.total} value={boundedProgress(update.done, update.total)} />
          <small className="muted">{formatSize(update.done)} / {formatSize(update.total)}</small>
        </>}
      </section>
    </Dialog>
    <ModelSettingsDialog open={dialog === 'model-settings'} onClose={() => setDialog('settings')} read={read} post={post} />
    <ConnectionSettingsDialog open={dialog === 'connection'} connection={connection}
      locked={connection?.kind === 'server' ? serverRunning : clientRunning}
      onClose={() => setDialog(connection?.returnTo ?? null)} onSaved={refreshConnection} read={read} post={post} />
    <ConfirmDialog open={dialog === 'prepare-runtime'} title="准备首次运行" confirmLabel="下载并启动" onClose={() => setDialog(null)} onConfirm={() => {
      setDialog(null);
      void prepareForStart('runtime');
    }}>
      <p>将下载并安装推理依赖{setup?.runtime?.download_bytes ? `，约 ${gb(setup.runtime.download_bytes)}` : ''}。</p>
      {setup?.model.state !== 'ok' && <p>环境就绪后，将从 Hugging Face 下载约 {gb(setup?.bytes || 0)} 的 Lumine 2 模型。</p>}
    </ConfirmDialog>
    <ConfirmDialog open={dialog === 'download'} title="下载 Lumine2 模型" confirmLabel="下载并启动" onClose={() => setDialog(null)} onConfirm={() => {
      setDialog(null);
      void prepareForStart('model');
    }}><p>将从 Hugging Face 下载约 {gb(setup?.bytes || 0)}。下载完成并通过校验后会启动模型服务。</p></ConfirmDialog>
    <Dialog compact open={dialog === 'import'} title="导入已下载的模型" onClose={() => setDialog(null)}
      footer={<>
        <Button type="button" variant="subtle" onClick={() => setDialog(null)}>取消</Button>
        <Button type="submit" form="import-model" variant="primary" disabled={!path.trim() || blocked}>
          校验并导入
        </Button>
      </>}>
      <p>选择包含模型配置和全部权重分片的文件夹。校验通过后直接读取原目录。</p>
      <form id="import-model" className="import-path" onSubmit={event => {
        event.preventDefault();
        if (blocked || !path.trim()) return;
        setDialog(null);
        void perform('/api/setup/import', { path: path.trim() });
      }}>
        <TextField aria-label="模型目录" value={path} placeholder={'例如 D:\\Models\\Lumine2'}
          onChange={event => setPath(event.target.value)} />
        <Button type="button" disabled={blocked} onClick={() => {
          if (window.chrome?.webview) window.chrome.webview.postMessage('browse');
          else void perform('/api/setup/browse');
        }}>浏览</Button>
      </form>
    </Dialog>
  </div>;
}

const overlay = new URLSearchParams(window.location.search).get('view') === 'game-overlay';
createRoot(document.getElementById('root')).render(overlay ? <GameOverlay /> : <App />);
