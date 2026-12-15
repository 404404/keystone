export function num(value: unknown, fallback = 0): number {
  const n = Number(value)
  return Number.isFinite(n) ? n : fallback
}

export function fmtInt(value: unknown, locale = "en-US"): string {
  return Math.trunc(num(value)).toLocaleString(locale)
}

export function fmtBytes(value: unknown): string {
  const n = Math.max(0, num(value))
  if (!n) return "0 B"
  if (n < 1024) return `${Math.trunc(n)} B`
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(0)} KB`
  if (n < 1024 ** 3) {
    const mb = n / 1024 ** 2
    return `${mb >= 100 ? mb.toFixed(0) : mb.toFixed(1)} MB`
  }
  return `${(n / 1024 ** 3).toFixed(2)} GB`
}

export function fmtLatency(ms: unknown, locale?: string): string {
  const v = Math.trunc(num(ms))
  if (v <= 0) return "—"
  const format = (n: number, digits = 0) => new Intl.NumberFormat(locale ?? "en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(n)
  return v < 1000 ? `${format(v)} ms` : `${format(v / 1000, 1)}s`
}

export function fmtPercent(fraction: unknown, locale?: string): string {
  return new Intl.NumberFormat(locale ?? "en-US", {
    style: "percent",
    maximumFractionDigits: 0,
  }).format(num(fraction))
}

/** Local wall-clock time, e.g. "14:22:05". */
export function fmtClock(ts: unknown, locale = "en-GB"): string {
  const v = num(ts)
  if (v <= 0) return "—"
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return "—"
  return d.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit", second: "2-digit" })
}

export function fmtDateTime(ts: unknown, locale?: string): string {
  const v = num(ts)
  if (v <= 0) return "—"
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return "—"
  return d.toLocaleString(locale, {
    weekday: "short",
    year: "numeric",
    timeZoneName: "short",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  })
}

/** "Jun 15, 14:22" */
export function fmtShortDateTime(ts: unknown, locale?: string): string {
  const v = num(ts)
  if (v <= 0) return "—"
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return "—"
  const date = d.toLocaleDateString(locale, { month: "short", day: "numeric" })
  const time = d.toLocaleTimeString(locale ?? "en-GB", { hour: "2-digit", minute: "2-digit" })
  return `${date}, ${time}`
}

/** Compact relative time: "now", "42s ago", "5m ago", "3h ago", "2d ago". */
export function fmtRelative(ts: unknown, now: number, locale?: string): string {
  const v = num(ts)
  if (v <= 0) return "—"
  const seconds = Math.round((now - v) / 1000)
  if (!locale) return fmtAge(seconds)
  const relative = new Intl.RelativeTimeFormat(locale, { numeric: "auto" })
  if (seconds < 5) return relative.format(0, "second")
  if (seconds < 60) return relative.format(-seconds, "second")
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return relative.format(-minutes, "minute")
  const hours = Math.floor(minutes / 60)
  if (hours < 48) return relative.format(-hours, "hour")
  return relative.format(-Math.floor(hours / 24), "day")
}

export function fmtAge(s: number): string {
  if (s < 5) return "now"
  if (s < 60) return `${s}s ago`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ago`
  const h = Math.floor(m / 60)
  if (h < 48) return `${h}h ago`
  return `${Math.floor(h / 24)}d ago`
}

/** Day bucket label used to group the activity timeline. */
export function fmtDayLabel(ts: number, now: number, locale?: string): string {
  const d = new Date(ts)
  const today = new Date(now)
  const startOf = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diffDays = Math.round((startOf(today) - startOf(d)) / 86_400_000)
  if (diffDays === 0) return "Today"
  if (diffDays === 1) return "Yesterday"
  return d.toLocaleDateString(locale, { weekday: "long", month: "short", day: "numeric" })
}

export function dayKey(ts: number): string {
  const d = new Date(ts)
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`
}
