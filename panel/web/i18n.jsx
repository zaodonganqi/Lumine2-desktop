// SPDX-License-Identifier: GPL-3.0-only
import { createContext, useContext, useLayoutEffect, useMemo, useState } from 'react';
import { UiProvider, defaultUiText } from '@pudding/ui/i18n';
import zhCN from '../../launcher/locales/zh-CN.json';
import enUS from '../../launcher/locales/en-US.json';

const catalogs = { 'zh-CN': zhCN, 'en-US': enUS };
const LocaleContext = createContext(null);
export const languageOptions = [
  { value: 'zh-CN', label: '简体中文' },
  { value: 'en-US', label: 'English' },
];

export function normalizeLocale(locale) {
  return Object.hasOwn(catalogs, locale) ? locale : 'zh-CN';
}

export function translate(locale, key, ...args) {
  const template = catalogs[normalizeLocale(locale)][key] ?? zhCN[key];
  return template?.replace(/\{(\d+)\}/g, (token, index) => String(args[index] ?? token)) ?? key;
}

export function useLocale() {
  return useContext(LocaleContext);
}

export function useText() {
  return useLocale().t;
}

export function LocaleProvider({ initialLocale, children }) {
  const [locale, setLocale] = useState(() => normalizeLocale(initialLocale));
  const context = useMemo(() => ({
    locale,
    setLocale,
    t: (key, ...args) => translate(locale, key, ...args),
  }), [locale]);
  const uiText = useMemo(() => ({
    ...defaultUiText,
    common: { close: context.t('common.close'), cancel: context.t('common.cancel') },
    controls: { selectPlaceholder: context.t('common.select') },
  }), [context]);

  useLayoutEffect(() => {
    document.documentElement.lang = locale;
    document.title = context.t('app.name');
  }, [context, locale]);

  return <LocaleContext.Provider value={context}>
    <UiProvider text={uiText}>{children}</UiProvider>
  </LocaleContext.Provider>;
}
