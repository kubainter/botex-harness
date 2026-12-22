import { ref, computed } from 'vue'
import { en } from './locales/en'
import { pl } from './locales/pl'

export type UiLang = 'en' | 'pl'

const STORAGE_KEY_LANG = 'botex_ui_lang'

const initialLang = ((): UiLang => {
  if (typeof localStorage !== 'undefined') {
    const saved = localStorage.getItem(STORAGE_KEY_LANG)
    if (saved === 'pl' || saved === 'en') return saved
  }
  return 'pl'
})()

if (typeof document !== 'undefined') {
  document.documentElement.lang = initialLang
}

export const currentLang = ref<UiLang>(initialLang)

export function setUiLang(lang: UiLang) {
  currentLang.value = lang
  if (typeof document !== 'undefined') {
    document.documentElement.lang = lang
  }
  if (typeof localStorage !== 'undefined') {
    localStorage.setItem(STORAGE_KEY_LANG, lang)
  }
}


const MESSAGES: Record<UiLang, Record<string, string>> = {
  en,
  pl
}

export function useI18n() {
  const lang = computed(() => currentLang.value)
  function t(key: string): string {
    const val = MESSAGES[currentLang.value]?.[key] ?? MESSAGES.en[key]
    if (val === undefined && import.meta.env.DEV) console.warn('[i18n] missing key:', key)
    return val ?? key
  }

  // Count-aware lookup: `${key}.{one,few,many,other}` selected by Intl.PluralRules
  // for the active locale (Polish needs three forms, English two). Falls back
  // across missing forms so partial key sets stay usable.
  const pluralRuleCache: Partial<Record<UiLang, Intl.PluralRules>> = {}
  function tn(key: string, count: number): string {
    const lang = currentLang.value
    const rules = (pluralRuleCache[lang] ??= new Intl.PluralRules(lang))
    const category = rules.select(count)
    for (const suffix of [category, 'other', 'many', 'few', 'one']) {
      const k = `${key}.${suffix}`
      const val = MESSAGES[lang]?.[k] ?? MESSAGES.en[k]
      if (val !== undefined) return val
    }
    // Bare-key fallback: invariable strings (abbreviated units) need no suffix set.
    const bare = MESSAGES[lang]?.[key] ?? MESSAGES.en[key]
    if (bare !== undefined) return bare
    if (import.meta.env.DEV) console.warn('[i18n] missing plural key:', key)
    return key
  }

  // Minimal interpolation for count patterns: replaces {n} in the translated string.
  function tc(key: string, count: number): string {
    return tn(key, count).replace('{n}', String(count))
  }
  return {
    lang,
    locale: lang,
    setUiLang,
    setLocale: setUiLang,
    t,
    tn,
    tc
  }
}
