import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react'
import type { DiagnosticsInfo } from '../../../api/types'

vi.mock('../../../api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../api/client')>()),
  getDiagnostics: vi.fn(),
  setDeveloperMode: vi.fn(),
  dumpDiagnostics: vi.fn(),
  revealLogs: vi.fn(),
}))

import { dumpDiagnostics, getDiagnostics, setDeveloperMode } from '../../../api/client'
import { DEVELOPER_MODE_CHANGED } from '../../../hooks/useDeveloperMode'
import DeveloperSection from '../DeveloperSection'

const info = (over: Partial<DiagnosticsInfo> = {}): DiagnosticsInfo => ({
  developer_mode: true,
  log_dir: '/data/logs',
  log_files: [{ name: 'mingly.log', bytes: 2048 }, { name: 'crash.log', bytes: 0 }],
  ...over,
})

beforeEach(() => {
  vi.mocked(getDiagnostics).mockResolvedValue(info())
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('DeveloperSection', () => {
  it('shows the server switch state (on by default) and the log folder', async () => {
    render(<DeveloperSection shield={false} />)
    const sw = await screen.findByRole('switch', { name: 'Enable developer mode' })
    expect(sw.getAttribute('aria-checked')).toBe('true')
    expect(screen.getByText('/data/logs')).toBeTruthy()
    expect(screen.getByText(/2 files, 2 KB/)).toBeTruthy()
  })

  it('turning it off saves to the server and tells other screens', async () => {
    vi.mocked(setDeveloperMode).mockResolvedValue({ enabled: false })
    const heard: boolean[] = []
    const onChange = (e: Event) => heard.push((e as CustomEvent<boolean>).detail)
    window.addEventListener(DEVELOPER_MODE_CHANGED, onChange)
    render(<DeveloperSection shield={false} />)
    fireEvent.click(await screen.findByRole('switch', { name: 'Enable developer mode' }))
    await waitFor(() => expect(setDeveloperMode).toHaveBeenCalledWith(false))
    await waitFor(() => expect(heard).toEqual([false]))
    expect(screen.getByRole('switch', { name: 'Enable developer mode' }).getAttribute('aria-checked')).toBe('false')
    window.removeEventListener(DEVELOPER_MODE_CHANGED, onChange)
  })

  it('a failed save reverts the switch', async () => {
    vi.mocked(setDeveloperMode).mockRejectedValue(new Error('boom'))
    render(<DeveloperSection shield={false} />)
    fireEvent.click(await screen.findByRole('switch', { name: 'Enable developer mode' }))
    await waitFor(() => expect(setDeveloperMode).toHaveBeenCalled())
    await waitFor(() =>
      expect(screen.getByRole('switch', { name: 'Enable developer mode' }).getAttribute('aria-checked')).toBe('true'))
  })

  it('capture shows connector health and the task dump', async () => {
    vi.mocked(dumpDiagnostics).mockResolvedValue({
      tasks: 'asyncio task dump: 1 task(s)\n- tg_reconnect_watchdog [pending] _watchdog',
      connectors: [{ account: 'telegram:1', state: 'ready', error: null, last_stored_message_age: '10d', messages: 5 }],
    })
    render(<DeveloperSection shield={false} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Capture' }))
    expect(await screen.findByText(/tg_reconnect_watchdog/)).toBeTruthy()
    expect(screen.getByText(/"last_stored_message_age":"10d"/)).toBeTruthy()
  })
})
