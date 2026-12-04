import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Button } from '@pudding/ui/Button';
import { MotionSwitch } from '@pudding/ui/controls/MotionSwitch';
import { Select } from '@pudding/ui/controls/Select';
import { SettingRow } from '@pudding/ui/controls/SettingRow';
import { SlidingTabs } from '@pudding/ui/controls/SlidingTabs';
import { Switch } from '@pudding/ui/controls/Switch';
import { TextField } from '@pudding/ui/controls/TextField';
import { Dialog } from '@pudding/ui/overlay/Dialog';
import { useText } from './i18n';

const isNumber = kind => kind === 'int' || kind === 'float';
const contextPresets = [8, 16, 32, 48, 64, 96, 128].map(k => ({
  value: String(k * 1024), label: `${k}K`,
}));

function ContextLengthControl({ field, value, defaultValue, disabled, onChange }) {
  const t = useText();
  const presets = contextPresets.filter(({ value }) => Number(value) >= (field.min ?? 0) && Number(value) <= (field.max ?? Infinity));
  const defaultLabel = defaultValue == null ? t('common.auto')
    : t('model.default', defaultValue % 1024 === 0 ? `${defaultValue / 1024}K` : defaultValue);
  return <div className="context-length-control">
    <TextField aria-label={field.title} aria-describedby={`model-setting-${field.key}`}
      type="number" min={field.min} max={field.max} step={1}
      value={value ?? ''} placeholder={defaultLabel} disabled={disabled}
      onChange={({ target }) => onChange(target.value === '' && !target.validity.badInput ? null : target.value)} />
    <Select label={t(field.key === 'TRAIN_LEN' ? 'model.trainingPresets' : 'model.contextPresets')}
      value={String(value ?? '')} disabled={disabled}
      options={[{ value: '', label: defaultLabel }, ...presets]}
      onChange={preset => onChange(preset === '' ? null : Number(preset))} />
  </div>;
}

function SettingControl({ field, value, defaultValue, modelPath, disabled, onChange }) {
  const t = useText();
  if (field.read_only) {
    const label = field.key === 'MODEL_PATH' ? modelPath || field.read_only : field.read_only;
    return <span className="model-setting-value muted" title={label}>{label}</span>;
  }
  if (field.key === 'MAX_LEN' || field.key === 'TRAIN_LEN') {
    return <ContextLengthControl field={field} value={value} defaultValue={defaultValue}
      disabled={disabled} onChange={onChange} />;
  }
  const current = value ?? defaultValue;
  if (field.kind === 'bool') {
    return <Switch label={field.title} checked={current === true} disabled={disabled} onChange={onChange} />;
  }
  if (field.choices.length) {
    return <Select label={field.title} disabled={disabled} value={String(current ?? '')}
      options={field.choices.map(option => ({ ...option, value: String(option.value) }))}
      onChange={value => onChange(isNumber(field.kind) ? Number(value) : value)} />;
  }
  return <TextField aria-label={field.title} aria-describedby={`model-setting-${field.key}`}
    type={isNumber(field.kind) ? 'number' : 'text'} value={current ?? ''} disabled={disabled}
    min={field.min ?? undefined} max={field.max ?? undefined} step={field.kind === 'int' ? 1 : 'any'}
    placeholder={t(field.kind === 'path' ? 'model.bundledVocabulary' : 'common.auto')}
    onChange={event => onChange(event.target.value)} />;
}

export function ModelSettingsDialog({ open, onClose, read, post }) {
  const t = useText();
  const [data, setData] = useState(null);
  const [draft, setDraft] = useState(null);
  const [selected, setSelected] = useState('40');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const scroll = useRef(null);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setData(null);
    setDraft(null);
    setError('');
    read('/api/model-settings', controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setData(result);
      setDraft(result.profiles);
      setSelected(result.profile ?? '40');
    }).catch(error => {
      if (!controller.signal.aborted) setError(error.message);
    });
    return () => controller.abort();
  }, [open, read, attempt]);

  useLayoutEffect(() => {
    if (scroll.current) scroll.current.scrollTop = 0;
  }, [selected]);

  function setValue(key, value) {
    setDraft(current => {
      const fields = { ...current[selected] };
      if (value == null) delete fields[key];
      else fields[key] = value;
      return { ...current, [selected]: fields };
    });
    setError('');
  }

  async function save(event) {
    event.preventDefault();
    if (saving || !draft) return;
    const fields = new Map(data.groups.flatMap(group => group.fields.map(field => [field.key, field])));
    const profiles = Object.fromEntries(Object.entries(draft).map(([id, values]) => [id,
      Object.fromEntries(Object.entries(values).flatMap(([key, value]) => {
        const field = fields.get(key);
        if (value === '' && !field.choices.length) return [];
        return [[key, isNumber(field.kind) ? Number(value) : value]];
      })),
    ]));
    setSaving(true);
    setError('');
    try {
      await post('/api/model-settings', { profiles });
      onClose();
    } catch (error) {
      setError(error.message);
    } finally {
      setSaving(false);
    }
  }

  const series = ['40', '50'].map(id => ({ id, name: t('model.series', id) }));
  return <Dialog className="model-settings-dialog" open={open} title={t('settings.model')} onClose={onClose} dismissible={!saving}
    footer={data && draft ? <>
      <Button type="button" variant="subtle" disabled={saving || !Object.keys(draft[selected]).length}
        onClick={() => { setDraft(current => ({ ...current, [selected]: {} })); setError(''); }}>{t('model.restore')}</Button>
      <Button type="submit" variant="primary" form="model-settings-form" disabled={saving}>{t(saving ? 'common.saving' : 'common.save')}</Button>
    </> : undefined}>
    {data && draft ? <>
      <div className="model-profile-bar">
        <SlidingTabs items={series} value={selected} ariaLabel={t('model.profile')} onChange={setSelected} />
        <p className="muted">{data.gpu || t('model.profileAuto')}</p>
      </div>
      {error && <p className="result error" role="alert">{error}</p>}
      <form id="model-settings-form" className="model-settings-list" ref={scroll} onSubmit={save}
        onKeyDown={event => {
          if (event.key === 'Escape' && event.defaultPrevented
            && event.target.matches('[data-ui="select-trigger"][aria-expanded="true"]')) {
            event.stopPropagation();
          }
        }}>
        <MotionSwitch kind="panel" viewKey={selected}>
          {data.groups.map(group => <section className="model-settings-group" key={group.key ?? group.title} aria-label={group.title}>
            <h3>{group.title}</h3>
            {group.fields.map(field => {
              const unavailable = field.blackwell_only && selected !== '50';
              return <div className="model-setting" key={field.key} data-setting={field.key}>
                <SettingRow label={field.title} hint={<span id={`model-setting-${field.key}`}>
                  {field.subtitle}{unavailable && t('model.blackwellOnly')}</span>}>
                  <SettingControl field={field} modelPath={data.model_path} disabled={saving || unavailable}
                    value={draft[selected][field.key]} defaultValue={data.defaults[selected][field.key]}
                    onChange={value => setValue(field.key, value)} />
                </SettingRow>
              </div>;
            })}
          </section>)}
        </MotionSwitch>
      </form>
      <p className="model-settings-notice muted">{t('model.notice')}</p>
    </> : <div className="empty" role={error ? 'alert' : 'status'}>
      <p className={error ? 'error' : undefined}>{error || t('model.loading')}</p>
      {error && <Button type="button" onClick={() => setAttempt(current => current + 1)}>{t('common.retry')}</Button>}
    </div>}
  </Dialog>;
}
