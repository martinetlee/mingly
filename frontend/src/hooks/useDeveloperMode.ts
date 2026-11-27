import { useEffect, useState } from 'react'
import { getDeveloperMode } from '../api/client'

/** Fired on `window` (detail: the new boolean) after Settings switches Developer Mode. */
export const DEVELOPER_MODE_CHANGED = 'developer_mode_changed'

export function announceDeveloperMode(enabled: boolean) {
  window.dispatchEvent(new CustomEvent<boolean>(DEVELOPER_MODE_CHANGED, { detail: enabled }))
}

/** The server-side Developer Mode switch (on by default), kept live across screens. */
export function useDeveloperMode(): boolean {
  const [enabled, setEnabled] = useState(false)
  useEffect(() => {
    let alive = true
    getDeveloperMode()
      .then((r) => { if (alive) setEnabled(r.enabled) })
      .catch(() => { /* stays off for this screen; Settings reports load errors */ })
    const onChange = (e: Event) => setEnabled(Boolean((e as CustomEvent<boolean>).detail))
    window.addEventListener(DEVELOPER_MODE_CHANGED, onChange)
    return () => {
      alive = false
      window.removeEventListener(DEVELOPER_MODE_CHANGED, onChange)
    }
  }, [])
  return enabled
}
