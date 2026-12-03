import { useEffect, useLayoutEffect, useState } from 'react';
import { Button } from '@pudding/ui/Button';
import { Radio } from '@pudding/ui/controls/Radio';
import { SettingRow } from '@pudding/ui/controls/SettingRow';
import { SlidingTabs } from '@pudding/ui/controls/SlidingTabs';
import { TextField } from '@pudding/ui/controls/TextField';
import { MotionSwitch } from '@pudding/ui/controls/MotionSwitch';
import { Dialog } from '@pudding/ui/overlay/Dialog';

const sources = [{ id: 'lan', name: '局域网发现' }, { id: 'manual', name: '手动地址' }];
const loadingDevices = { devices: [], searching: true };

function ServerFields({ form, edit }) {
  return <>
    <SettingRow label="设备名称" hint="方便从客户端的设备列表认出这台电脑。">
      <TextField aria-label="设备名称" required maxLength={64} value={form.name} onChange={event => edit('name', event.target.value)} />
    </SettingRow>
    <SettingRow label="监听地址" hint="用 0.0.0.0 监听全部网卡，或填写本机 IPv4 地址。">
      <TextField aria-label="监听地址" required inputMode="decimal" maxLength={15}
        value={form.host} onChange={event => edit('host', event.target.value)} />
    </SettingRow>
    <SettingRow label="服务端口" hint="客户端访问模型服务时使用的端口。">
      <TextField aria-label="服务端口" type="number" min={1} max={65535} step={1} required
        value={form.port} onChange={event => edit('port', event.target.value)} />
    </SettingRow>
    <SettingRow label="P2P 端口" hint="QUIC 和 TCP 直连共用，留空自动选择。">
      <TextField aria-label="P2P 端口" type="number" min={1} max={65535} step={1} placeholder="自动"
        value={form.peerPort} onChange={event => edit('peerPort', event.target.value)} />
    </SettingRow>
  </>;
}

function DeviceList({ list, selected, onSelect, onRefresh }) {
  return <div className="connection-devices">
    <div className="heading">
      <h3>服务端设备</h3>
      <Button variant="subtle" type="button" disabled={list.searching} onClick={onRefresh}>刷新</Button>
    </div>
    <label className="connection-device">
      <Radio name="lan-device" value="" checked={selected === ''} onChange={() => onSelect('')} />
      <span className="connection-device-copy"><strong>自动选择</strong><small>局域网只有一台服务端时自动连接。</small></span>
    </label>
    {list.devices.length ? <div className="connection-device-list">
      {list.devices.map(device => <label className="connection-device" key={device.id}>
        <Radio name="lan-device" value={device.id} checked={selected === device.id} onChange={() => onSelect(device.id)} />
        <span className="connection-device-copy">
          <strong>{device.name}</strong><small>{device.host}:{device.port}</small>
        </span>
        <span className="muted connection-device-link">{device.links.length ? 'P2P' : 'HTTP'}</span>
      </label>)}
    </div> : <div className="empty connection-device-empty" role="status">
      {list.searching ? '正在寻找局域网服务端…' : '暂未发现服务端'}
    </div>}
    {selected && !list.devices.some(device => device.id === selected) &&
      <p className="muted" role="status">之前选择的服务端暂未发现。</p>}
  </div>;
}

export function ConnectionSettingsDialog({ open, connection, locked, onClose, onSaved, read, post }) {
  const [form, setForm] = useState(null);
  const [list, setList] = useState(null);
  const [working, setWorking] = useState('');
  const [error, setError] = useState('');
  const [checked, setChecked] = useState(false);
  const server = connection?.kind === 'server';
  const loadingList = list === null || list.searching;

  useLayoutEffect(() => {
    if (!open || !connection) return;
    const settings = connection.initial;
    setForm(connection.kind === 'server' ? {
      name: settings.server_name, host: settings.server_host, port: String(settings.server_port),
      peerPort: settings.server_peer_port ? String(settings.server_peer_port) : '',
    } : {
      source: settings.remote_source, device: settings.remote_device, host: settings.remote_host, port: String(settings.remote_port),
    });
    setList(null);
    setError('');
    setChecked(false);
  }, [open, connection]);

  useEffect(() => {
    if (!open || server || form?.source !== 'lan' || !loadingList) return;
    const controller = new AbortController();
    let timer;
    async function poll() {
      try {
        const result = await read('/api/lan/devices', controller.signal);
        if (controller.signal.aborted) return;
        setList(result);
        if (result.searching) timer = setTimeout(poll, 1000);
      } catch (error) {
        if (controller.signal.aborted) return;
        setList(current => ({ devices: current?.devices || [], searching: false }));
        setError(error.message);
      }
    }
    poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [open, server, form?.source, loadingList, read]);

  function edit(key, value) {
    if (locked || working) return;
    setForm(current => ({ ...current, [key]: value }));
    setChecked(false);
    setError('');
  }

  async function refresh() {
    setWorking('refresh');
    try {
      setError('');
      setList(await post('/api/lan/refresh'));
    } catch (error) { setError(error.message); }
    finally { setWorking(''); }
  }

  async function check() {
    setWorking('check');
    setError('');
    setChecked(false);
    try {
      await post('/api/client/check', { host: form.host, port: Number(form.port), save: false });
      setChecked(true);
    } catch (error) { setError(error.message); }
    finally { setWorking(''); }
  }

  async function save(event) {
    event.preventDefault();
    if (!form || locked || working) return;
    setWorking('save');
    setError('');
    try {
      await post(server ? '/api/server/connection' : '/api/client/connection', server
        ? { name: form.name, host: form.host, port: Number(form.port), peer_port: Number(form.peerPort) }
        : { source: form.source, device: form.device, host: form.host, port: Number(form.port) });
      await onSaved();
      onClose();
    } catch (error) { setError(error.message); }
    finally { setWorking(''); }
  }

  return <Dialog compact className="connection-dialog" open={open} title={server ? '服务端配置' : '客户端配置'}
    dismissible={!working} onClose={onClose} footer={form && <Button type="submit" variant="primary" form="connection-form"
      disabled={locked || Boolean(working)}>{working === 'save' ? '保存中' : '保存'}</Button>}>
    {locked && <p className="muted">{server ? '停止模型后可编辑监听设置。' : '停止游戏任务后可切换服务端。'}</p>}
    {form && <form id="connection-form" className="connection-form" onSubmit={save}>
      <fieldset disabled={locked || Boolean(working)} className="connection-fields">
        {server ? <ServerFields form={form} edit={edit} /> : <>
          <SlidingTabs items={sources} value={form.source} ariaLabel="连接方式" onChange={source => edit('source', source)} />
          <MotionSwitch kind="panel" viewKey={form.source}>
            {form.source === 'lan' ? <DeviceList list={list || loadingDevices} selected={form.device} onSelect={device => edit('device', device)} onRefresh={refresh} /> : <>
              <SettingRow label="服务端地址" hint="填服务电脑的局域网 IPv4 地址。">
                <TextField aria-label="服务端地址" required maxLength={15} inputMode="decimal" placeholder="192.168.1.20"
                  value={form.host} onChange={event => edit('host', event.target.value)} />
              </SettingRow>
              <SettingRow label="服务端口" hint="使用服务电脑配置的服务端口。">
                <TextField aria-label="服务端口" type="number" min={1} max={65535} step={1} required
                  value={form.port} onChange={event => edit('port', event.target.value)} />
              </SettingRow>
              <div className="connection-test">
                <Button type="button" disabled={!form.host.trim() || Number(form.port) < 1 || Number(form.port) > 65535}
                  onClick={check}>{working === 'check' ? '测试中' : '测试连接'}</Button>
                {checked && <span className="muted" role="status">服务端可连接</span>}
              </div>
            </>}
          </MotionSwitch>
        </>}
      </fieldset>
      {error && <p className="result error" role="alert">{error}</p>}
    </form>}
  </Dialog>;
}
