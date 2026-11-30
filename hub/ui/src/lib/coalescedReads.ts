import { ApiError, sendingFor, takeSendReceivers, type SendReceiver } from '@/api/client'

/** What a many-key read answers: each found key's body, and the keys it does not have. */
export interface ManyAnswer<V> {
  found: Record<string, V>
  missing: string[]
}

/**
 * Per-key reads issued in the same tick, sent as one request.
 *
 * Each caller still reads one key, under its own query key, with its own invalidation and refetch;
 * only the transport is shared. The rail mounts one conversation listing per registered project in
 * one commit, so opening the app sent one request per project (25 on the trial Hub, queued six at a
 * time behind each other). Now those reads leave together.
 *
 * A key read alone — an event refreshing one project's listing — goes to the single-key route, as
 * it did before, and so does every key when the many-key request fails. A key the many-key route
 * reports missing is refused as the single-key route refuses it, with a 404, so callers cannot
 * tell the two transports apart.
 *
 * `maxKeys` is how many keys the many-key route accepts in one request. More keys than that leave
 * in several requests of at most `maxKeys` each: a route that refuses a long list would otherwise
 * send every key to its own route (BWYCS-8: 215 projects against a limit of 200 were 215 reads).
 */
export function coalescedReads<V>(
  readOne: (key: string) => Promise<V>,
  readMany: (keys: string[]) => Promise<ManyAnswer<V>>,
  missingDetail: (key: string) => string,
  maxKeys = Infinity,
): (key: string) => Promise<V> {
  type Callers = Map<
    string,
    Array<{ resolve: (value: V) => void; reject: (error: unknown) => void; told: SendReceiver[] }>
  >
  let waiting: Callers | null = null

  const flush = () => {
    const batch = waiting
    waiting = null
    if (!batch) return
    const keys = [...batch.keys()]
    for (let start = 0; start < keys.length; start += maxKeys) send(batch, keys.slice(start, start + maxKeys))
  }

  const send = (batch: Callers, keys: string[]) => {
    // Whoever expected each caller's request is told the one that carries it (`expectSend`).
    const told = keys.flatMap((key) => (batch.get(key) ?? []).flatMap((caller) => caller.told))
    const readOneFor = (key: string) =>
      sendingFor(
        (batch.get(key) ?? []).flatMap((caller) => caller.told),
        () => readOne(key),
      )
    const settle = (key: string, outcome: { value: V } | { error: unknown }) => {
      for (const caller of batch.get(key) ?? []) {
        if ('value' in outcome) caller.resolve(outcome.value)
        else caller.reject(outcome.error)
      }
    }
    if (keys.length === 1) {
      readOneFor(keys[0]).then(
        (value) => settle(keys[0], { value }),
        (error) => settle(keys[0], { error }),
      )
      return
    }
    sendingFor(told, () => readMany(keys)).then(
      (answer) => {
        // An answer without the expected shape is read key by key below, never taken as "none".
        const found = answer?.found ?? {}
        const missing = answer?.missing ?? []
        for (const key of keys) {
          if (Object.prototype.hasOwnProperty.call(found, key)) settle(key, { value: found[key] })
          else if (missing.includes(key)) {
            settle(key, { error: new ApiError(404, JSON.stringify({ detail: missingDetail(key) })) })
          } else {
            // Not answered either way: read it on its own rather than invent an answer.
            readOneFor(key).then(
              (value) => settle(key, { value }),
              (error) => settle(key, { error }),
            )
          }
        }
      },
      // A Hub without the many-key route (a bundle reloaded before its Hub restarted onto the code
      // that serves it) still answers every key from its own route, as before.
      () =>
        keys.forEach((key) =>
          readOneFor(key).then(
            (value) => settle(key, { value }),
            (error) => settle(key, { error }),
          ),
        ),
    )
  }

  return (key: string) =>
    new Promise<V>((resolve, reject) => {
      if (!waiting) {
        waiting = new Map()
        // A macrotask, not a microtask: the reads one render mounts start across several effects,
        // and all of them have run before the next task.
        setTimeout(flush, 0)
      }
      const callers = waiting.get(key) ?? []
      callers.push({ resolve, reject, told: takeSendReceivers() })
      waiting.set(key, callers)
    })
}

/** One coalescer per group (a lifecycle, a project), created on first use. */
export function coalescedReadsByGroup<V>(
  make: (group: string) => (key: string) => Promise<V>,
): (group: string, key: string) => Promise<V> {
  const groups = new Map<string, (key: string) => Promise<V>>()
  return (group, key) => {
    let read = groups.get(group)
    if (!read) {
      read = make(group)
      groups.set(group, read)
    }
    return read(key)
  }
}
