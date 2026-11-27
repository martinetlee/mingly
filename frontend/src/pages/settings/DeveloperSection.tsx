import { useEffect, useState } from 'react'
import {
  dumpDiagnostics, getDiagnostics, revealLogs, setDeveloperMode as apiSetDeveloperMode,
} from '../../api/client'
import type { DiagnosticsDump, DiagnosticsInfo } from '../../api/types'
import { announceDeveloperMode } from '../../hooks/useDeveloperMode'
import { useAsyncAction } from '../../hooks/useAsyncAction'
import { reportError } from '../../lib/toast'
import { Card, Section, Switch, copyText } from './shared'

const smallButton = 'rounded-lg border border-slate-600 bg-slate-700 px-3 py-2 text-xs font-medium text-slate-300 hover:bg-slate-600 disabled:opacity-50'

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`
  return `${(n / (1024 * 1024)).toFixed(1)} MB`
}

function dumpText(d: DiagnosticsDump): string {
  return [
    'Connectors:',
    ...d.connectors.map((c) => JSON.stringify(c)),
    '',
    d.tasks,
  ].join('\n')
}

export default function DeveloperSection({ shield }: { shield: boolean }) {
  const [info, setInfo] = useState<DiagnosticsInfo | null>(null)
  const [dump, setDump] = useState<DiagnosticsDump | null>(null)

  const load = () =>
    getDiagnostics()
      .then(setInfo)
      .catch((e) => reportError(e, 'Failed to load developer settings'))

  useEffect(() => { void load() }, [])

  // Optimistic; a failed write reverts the switch (useAsyncAction toasts the error)
  const toggle = useAsyncAction(async (next: boolean) => {
    setInfo((i) => (i ? { ...i, developer_mode: next } : i))
    try {
      const res = await apiSetDeveloperMode(next)
      setInfo((i) => (i ? { ...i, developer_mode: res.enabled } : i))
      announceDeveloperMode(res.enabled)
    } catch (e) {
      setInfo((i) => (i ? { ...i, developer_mode: !next } : i))
      throw e
    }
  }, { errorContext: "Couldn't update Developer Mode" })

  const capture = useAsyncAction(async () => {
    setDump(await dumpDiagnostics())
    void load() // the dump grew the log
  }, { errorContext: "Couldn't capture diagnostics" })

  const reveal = useAsyncAction(async () => { await revealLogs() }, { errorContext: "Couldn't open Finder" })

  const enabled = info?.developer_mode ?? false
  const totalBytes = info?.log_files.reduce((sum, f) => sum + f.bytes, 0) ?? 0

  return (
    <Section
      title="Developer Mode"
      description="Detailed logs for diagnosing problems. Logs hold ids, counts and timings — never message text, addresses, phone numbers or keys."
    >
      <Card>
        <div className="flex items-center justify-between gap-3">
          <div>
            <p className="text-sm text-slate-200">Enable developer mode</p>
            <p className="text-xs text-slate-400 mt-0.5">
              On by default. Adds detailed logs and a health line for every connected account every 5 minutes.
              Warnings and errors are always logged, even when this is off.
              {shield && ' Also shows the Shield pipeline tools.'}
            </p>
          </div>
          <Switch
            checked={enabled}
            disabled={!info || toggle.pending}
            onChange={(next) => void toggle.run(next)}
            label="Enable developer mode"
          />
        </div>

        {info && (
          <div className="mt-4 space-y-3 border-t border-slate-700 pt-4">
            <div>
              <label className="mb-1.5 block text-xs font-medium text-slate-400">Log folder</label>
              <div className="flex items-center gap-2">
                <code className="flex-1 truncate rounded-lg border border-slate-600 bg-slate-900 px-3 py-2 text-xs text-slate-300">{info.log_dir}</code>
                <button type="button" onClick={() => void copyText(info.log_dir, 'Path copied')} className={smallButton}>Copy</button>
                <button type="button" onClick={() => void reveal.run()} disabled={reveal.pending} className={smallButton}>Show in Finder</button>
              </div>
              <p className="mt-1 text-[11px] text-slate-500">
                {info.log_files.length} file{info.log_files.length === 1 ? '' : 's'}, {formatBytes(totalBytes)} (rotated; older files are deleted automatically).
              </p>
            </div>

            <div>
              <div className="flex items-center justify-between gap-3">
                <div>
                  <p className="text-sm text-slate-200">Capture diagnostics</p>
                  <p className="text-xs text-slate-400 mt-0.5">
                    Snapshot every background task and each account's connection health, for when something stops
                    syncing without an error. Also saved to the log.
                  </p>
                </div>
                <button type="button" onClick={() => void capture.run()} disabled={capture.pending} className={smallButton}>
                  {capture.pending ? 'Capturing…' : 'Capture'}
                </button>
              </div>
              {dump && (
                <div className="mt-3">
                  <pre className="max-h-80 overflow-auto rounded-lg border border-slate-600 bg-slate-900 p-3 text-[11px] leading-relaxed text-slate-300 whitespace-pre">{dumpText(dump)}</pre>
                  <div className="mt-2 flex gap-2">
                    <button type="button" onClick={() => void copyText(dumpText(dump), 'Diagnostics copied')} className={smallButton}>Copy</button>
                    <button type="button" onClick={() => setDump(null)} className={smallButton}>Hide</button>
                  </div>
                </div>
              )}
            </div>
          </div>
        )}
      </Card>
    </Section>
  )
}
