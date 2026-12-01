export const REPORT_TYPE_OPTIONS = [
  { id: 'engineering', label: 'Engineering Report' },
  { id: 'roof', label: 'Roof Report' },
  { id: 'window_test', label: 'Window Test Report' },
] as const

export function reportTypeLabel(id: string | null | undefined): string | null {
  if (!id) return null
  return REPORT_TYPE_OPTIONS.find(option => option.id === id)?.label ?? null
}
