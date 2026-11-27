/** Developer Mode and diagnostics (backend/logs.py, backend/diagnostics.py). */

import { request } from '../lib/http'
import type { DiagnosticsDump, DiagnosticsInfo } from './types'

export const getDeveloperMode = () =>
  request<{ enabled: boolean }>('/api/settings/prefs/developer-mode')

export const setDeveloperMode = (enabled: boolean) =>
  request<{ enabled: boolean }>('/api/settings/prefs/developer-mode', {
    method: 'POST',
    body: JSON.stringify({ enabled }),
  })

export const getDiagnostics = () =>
  request<DiagnosticsInfo>('/api/settings/diagnostics')

export const dumpDiagnostics = () =>
  request<DiagnosticsDump>('/api/settings/diagnostics/dump', { method: 'POST' })

export const revealLogs = () =>
  request<{ success: boolean }>('/api/settings/diagnostics/reveal-logs', { method: 'POST' })
