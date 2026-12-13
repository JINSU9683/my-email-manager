import { useSyncExternalStore } from 'react'

const key = 'mailmgr.qa.developer'
const change = 'mailmgr:qa-mode'
let memory: boolean | undefined

function read() {
  if (memory !== undefined) return memory
  try { return localStorage.getItem(key) === 'on' } catch { return false }
}

function subscribe(notify: () => void) {
  const reload = (event: StorageEvent) => {
    if (event.key === null || event.key === key) { memory = undefined; notify() }
  }
  window.addEventListener(change, notify)
  window.addEventListener('storage', reload)
  return () => {
    window.removeEventListener(change, notify)
    window.removeEventListener('storage', reload)
  }
}

export const useDeveloperMode = () => useSyncExternalStore(subscribe, read)

export function toggleDeveloperMode() {
  const next = !read()
  try {
    localStorage.setItem(key, next ? 'on' : 'off')
    memory = undefined
  } catch { memory = next }
  window.dispatchEvent(new Event(change))
}
