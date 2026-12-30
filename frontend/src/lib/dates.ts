import { format, isValid } from 'date-fns'

// Prerendered (SSG) pages bake this in at build time, so the displayed year
// only rolls over on the next deploy after Jan 1 — not automatically at midnight.
export const CURRENT_YEAR = new Date().getFullYear()

/**
 * Safely format a date string using date-fns format().
 * Returns the formatted string if the input is valid, or empty string otherwise.
 * Prevents RangeError crashes from unparseable date values.
 */
export function formatBillingDate(dateStr: string | null | undefined): string {
  if (!dateStr) return ''
  const parsed = new Date(dateStr)
  if (!isValid(parsed)) return ''
  return format(parsed, 'MMMM d, yyyy')
}
