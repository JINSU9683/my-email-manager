import { useCallback, useEffect, useRef } from 'react'

export type PollOptions = {
  /** false면 폴링을 멈추고 진행 중인 요청을 취소한다. 기본 true. */
  enabled?: boolean
  /** 앞 요청이 끝난 뒤 다음 요청까지 기다리는 시간(ms). */
  intervalMs: number
  /** 마운트·활성화 시 즉시 한 번 실행할지. 기본 true. */
  immediate?: boolean
  /** 값이 바뀌면 진행 중 요청을 취소하고 폴링을 새로 시작한다. */
  resetKey?: unknown
}

/**
 * 앞 응답이 끝난 뒤 다음 요청을 예약하는 폴링 훅.
 * - 진행 중 요청이 있으면 겹쳐 보내지 않는다.
 * - 언마운트·비활성화 시 AbortController로 진행 중 요청을 끊는다.
 * - document.hidden이면 멈추고, 다시 보이면 즉시 한 번 실행한다.
 */
export function usePoll(
  task: (signal: AbortSignal) => Promise<void>,
  { enabled = true, intervalMs, immediate = true, resetKey }: PollOptions,
) {
  const taskRef = useRef(task)
  const intervalRef = useRef(intervalMs)
  const triggerRef = useRef<(() => Promise<void>) | null>(null)
  const rescheduleRef = useRef<(() => void) | null>(null)

  useEffect(() => {
    taskRef.current = task
  }, [task])

  useEffect(() => {
    intervalRef.current = intervalMs
    rescheduleRef.current?.()
  }, [intervalMs])

  useEffect(() => {
    if (!enabled) return
    let disposed = false
    let timer: number | null = null
    let controller: AbortController | null = null
    let inFlight: Promise<void> | null = null

    const clearTimer = () => {
      if (timer !== null) {
        window.clearTimeout(timer)
        timer = null
      }
    }

    const schedule = () => {
      clearTimer()
      if (disposed || document.hidden) return
      timer = window.setTimeout(() => {
        timer = null
        void run(false)
      }, intervalRef.current)
    }

    const run = (force: boolean): Promise<void> => {
      if (disposed) return Promise.resolve()
      if (inFlight) {
        if (!force) return inFlight
        controller?.abort()
      }
      clearTimer()
      const current = new AbortController()
      controller = current
      const promise = (async () => {
        try {
          await taskRef.current(current.signal)
        } finally {
          if (controller === current) {
            controller = null
            inFlight = null
            if (!disposed && !document.hidden) schedule()
          }
        }
      })()
      inFlight = promise
      return promise
    }

    const onVisibilityChange = () => {
      if (disposed) return
      if (document.hidden) {
        clearTimer()
      } else if (!inFlight) {
        void run(false)
      }
    }

    triggerRef.current = () => run(true)
    rescheduleRef.current = () => {
      if (timer !== null) schedule()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)

    if (!document.hidden) {
      if (immediate) void run(false)
      else schedule()
    }

    return () => {
      disposed = true
      clearTimer()
      controller?.abort()
      controller = null
      inFlight = null
      triggerRef.current = null
      rescheduleRef.current = null
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [enabled, immediate, resetKey])

  return useCallback(async () => {
    if (triggerRef.current) await triggerRef.current()
  }, [])
}
