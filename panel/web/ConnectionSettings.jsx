import { useEffect, useLayoutEffect, useState } from 'react';
import { Button } from '@pudding/ui/Button';
import { Radio } from '@pudding/ui/controls/Radio';
import { SettingRow } from '@pudding/ui/controls/SettingRow';
import { SlidingTabs } from '@pudding/ui/controls/SlidingTabs';
import { TextField } from '@pudding/ui/controls/TextField';
import { MotionSwitch } from '@pudding/ui/controls/MotionSwitch';
import { Dialog } from '@pudding/ui/overlay/Dialog';
import { useText } from './i18n';

const loadingDevices = { devices: [], searching: true };

function ServerFields({ form, edit }) {
  const t = useText();
  return <>
    <SettingRow label={t('connection.name')} hint={t('connection.nameHint')}>
      <TextField aria-label={t('connection.name')} required maxLength={64} value={form.name} onChange={event => edit('name', event.target.value)} />
    </SettingRow>
    <SettingRow label={t('connection.listenHost')} hint={t('connection.listenHint')}>
      <TextField aria-label={t('connection.listenHost')} required inputMode="decimal" maxLength={15}
        value={form.host} onChange={event => edit('host', event.target.value)} />
    </SettingRow>
    <SettingRow label={t('connection.port')} hint={t('connection.portHint')}>
      <TextField aria-label={t('connection.port')} type="number" min={1} max={65535} step={1} required
        value={form.port} onChange={event => edit('port', event.target.value)} />
    </SettingRow>
    <SettingRow label={t('connection.peerPort')} hint={t('connection.peerHint')}>
      <TextField aria-label={t('connection.peerPort')} type="number" min={1} max={65535} step={1} placeholder={t('common.auto')}
        value={form.peerPort} onChange={event => edit('peerPort', event.target.value)} />
    </SettingRow>
  </>;
}

function DeviceList({ list, selected, onSelect, onRefresh }) {
  const t = useText();
  return <div className="connection-devices">
    <div className="heading">
      <h3>{t('connection.devices')}</h3>
      <Button variant="subtle" type="button" disabled={list.searching} onClick={onRefresh}>{t('common.refresh')}</Button>
    </div>
    <label className="connection-device">
      <Radio name="lan-device" value="" checked={selected === ''} onChange={() => onSelect('')} />
      <span className="connection-device-copy"><strong>{t('connection.auto')}</strong><small>{t('connection.autoHint')}</small></span>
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
      {t(list.searching ? 'connection.searching' : 'connection.empty')}
    </div>}
    {selected && !list.devices.some(device => device.id === selected) &&
      <p className="muted" role="status">{t('connection.savedMissing')}</p>}
  </div>;
}

export function ConnectionSettingsDialog({ open, connection, locked, onClose, onSaved, read, post }) {
  const t = useText();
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

  const sources = ['lan', 'manual'].map(id => ({ id, name: t(`connection.${id}`) }));
  return <Dialog compact className="connection-dialog" open={open} title={t(server ? 'settings.server' : 'settings.client')}
    dismissible={!working} onClose={onClose} footer={form && <Button type="submit" variant="primary" form="connection-form"
      disabled={locked || Boolean(working)}>{t(working === 'save' ? 'common.saving' : 'common.save')}</Button>}>
    {locked && <p className="muted">{t(server ? 'connection.serverLocked' : 'connection.clientLocked')}</p>}
    {form && <form id="connection-form" className="connection-form" onSubmit={save}>
      <fieldset disabled={locked || Boolean(working)} className="connection-fields">
        {server ? <ServerFields form={form} edit={edit} /> : <>
          <SlidingTabs items={sources} value={form.source} ariaLabel={t('connection.source')} onChange={source => edit('source', source)} />
          <MotionSwitch kind="panel" viewKey={form.source}>
            {form.source === 'lan' ? <DeviceList list={list || loadingDevices} selected={form.device} onSelect={device => edit('device', device)} onRefresh={refresh} /> : <>
              <SettingRow label={t('connection.host')} hint={t('connection.hostHint')}>
                <TextField aria-label={t('connection.host')} required maxLength={15} inputMode="decimal" placeholder="192.168.1.20"
                  value={form.host} onChange={event => edit('host', event.target.value)} />
              </SettingRow>
              <SettingRow label={t('connection.port')} hint={t('connection.remotePortHint')}>
                <TextField aria-label={t('connection.port')} type="number" min={1} max={65535} step={1} required
                  value={form.port} onChange={event => edit('port', event.target.value)} />
              </SettingRow>
              <div className="connection-test">
                <Button type="button" disabled={!form.host.trim() || Number(form.port) < 1 || Number(form.port) > 65535}
                  onClick={check}>{t(working === 'check' ? 'connection.testing' : 'connection.test')}</Button>
                {checked && <span className="muted" role="status">{t('connection.reachable')}</span>}
              </div>
            </>}
          </MotionSwitch>
        </>}
      </fieldset>
      {error && <p className="result error" role="alert">{error}</p>}
    </form>}
  </Dialog>;
}
