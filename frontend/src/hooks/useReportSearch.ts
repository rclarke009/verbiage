import { useState, useCallback, useEffect, useRef } from 'react'
import type { FollowUpTurn, LookupResult, RetrievalDebug, Source } from '../types'

import { apiOrigin, getAuthFetchInit } from '../lib/api'

const RESULTS_STORAGE_KEY = 'verbiage-search-results'
const LEGACY_RESULTS_STORAGE_KEY = 'verbiage-search-results'

function resultsStorageKey(userId: string | null): string {
  return userId ? `${RESULTS_STORAGE_KEY}:${userId}` : `${RESULTS_STORAGE_KEY}:guest`
}

function newId(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) return crypto.randomUUID()
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`
}

function parseRetrievalDebug(raw: unknown): RetrievalDebug | null {
  if (!raw || typeof raw !== 'object') return null
  const d = raw as Record<string, unknown>
  if (typeof d.rewritten_query !== 'string' || typeof d.original_query !== 'string') {
    return null
  }
  return {
    retried: d.retried !== false,
    original_query: d.original_query,
    rewritten_query: d.rewritten_query,
  }
}

function loadStoredResults(storageKey: string): LookupResult[] {
  if (typeof window === 'undefined') return []
  try {
    const raw =
      window.localStorage.getItem(storageKey) ??
      (storageKey.endsWith(':guest')
        ? window.localStorage.getItem(LEGACY_RESULTS_STORAGE_KEY)
        : null)
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    // A result persisted mid-stream should not come back as "still streaming".
    return (parsed as LookupResult[]).map(r => ({
      ...r,
      streaming: false,
      followUps: (r.followUps ?? []).map(turn => ({ ...turn, streaming: false })),
    }))
  } catch {
    return []
  }
}

type RetrievalMode = 'vector' | 'lexical' | 'hybrid' | 'auto'

// Abort the stream if no bytes arrive for this long. The backend can die mid-stream
// (e.g. an OOM-killed worker); Render's proxy may hold the connection open, so the
// reader would otherwise hang forever with no error and the UI would spin indefinitely.
const STREAM_STALL_TIMEOUT_MS = 60000

const MAX_EXCLUDED_DOCS = 40

interface AskStreamHandlers {
  onToken: (token: string) => void
  onSources: (data: Record<string, unknown>) => void
  onError: (message: string) => void
  onDone: () => void
}

/** POST /ask/stream and apply SSE frames. Calls onDone when the stream ends. */
async function streamAsk(body: Record<string, unknown>, handlers: AskStreamHandlers): Promise<void> {
  const controller = new AbortController()
  const init = await getAuthFetchInit({
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: controller.signal,
  })

  let streamError: string | null = null
  let stalled = false
  let stallTimer: ReturnType<typeof setTimeout> | undefined
  const armStallTimer = () => {
    if (stallTimer) clearTimeout(stallTimer)
    stallTimer = setTimeout(() => {
      stalled = true
      controller.abort()
    }, STREAM_STALL_TIMEOUT_MS)
  }
  const clearStallTimer = () => {
    if (stallTimer) clearTimeout(stallTimer)
    stallTimer = undefined
  }

  try {
    armStallTimer()
    const response = await fetch(`${apiOrigin()}/ask/stream`, init)
    if (!response.ok) {
      const t = (await response.text()).trim()
      throw new Error(t || response.statusText || `HTTP ${response.status}`)
    }
    if (!response.body) throw new Error('No response body')

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let currentEvent = ''

    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      armStallTimer()
      buffer += decoder.decode(value, { stream: true })

      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''

      for (const line of lines) {
        if (line === '') {
          currentEvent = ''
          continue
        }
        if (line.startsWith('event:')) {
          currentEvent = line.slice(6).trim()
        } else if (line.startsWith('data:')) {
          const dataStr = line.slice(5).trim()
          try {
            const data = JSON.parse(dataStr) as Record<string, unknown>
            if (currentEvent === 'token' && typeof data.token === 'string') {
              handlers.onToken(data.token)
            } else if (currentEvent === 'sources') {
              handlers.onSources(data)
            } else if (currentEvent === 'error') {
              const detail = typeof data.detail === 'string' ? data.detail : ''
              streamError =
                detail === 'retrieval_failed'
                  ? 'Search failed while retrieving from the report library. Please try again.'
                  : detail || 'The server reported an error while searching.'
            }
          } catch {
            /* ignore malformed SSE lines */
          }
        }
      }
    }
  } catch (err) {
    if (stalled) {
      streamError =
        'The server stopped responding. It may have timed out or restarted mid-request. Please try again.'
    } else {
      const msg = err instanceof Error && err.message ? err.message : ''
      streamError = msg || 'Something went wrong while contacting the server.'
    }
  } finally {
    clearStallTimer()
    if (streamError) handlers.onError(streamError)
    handlers.onDone()
  }
}

function applySourceEvent<T extends LookupResult | FollowUpTurn>(
  prev: T,
  data: Record<string, unknown>,
): T {
  const corpusRaw = data.corpus
  const corpus = corpusRaw === 'demo' || corpusRaw === 'live' ? corpusRaw : null
  return {
    ...prev,
    sources: Array.isArray(data.sources) ? (data.sources as Source[]) : prev.sources,
    chunksUsed: typeof data.chunks_used === 'number' ? data.chunks_used : prev.chunksUsed,
    retrievalDebug: parseRetrievalDebug(data.retrieval_debug),
    corpus,
  }
}

function shownDocIds(result: LookupResult): string[] {
  const ids: string[] = []
  const seen = new Set<string>()
  const add = (sources: Source[]) => {
    for (const source of sources) {
      const docId = (source.doc_id || '').trim()
      if (!docId || seen.has(docId)) continue
      seen.add(docId)
      ids.push(docId)
    }
  }
  add(result.sources)
  for (const turn of result.followUps ?? []) add(turn.sources)
  return ids.slice(0, MAX_EXCLUDED_DOCS)
}

/**
 * Report search. Each call to `search` is an independent lookup. A reply on a
 * result sends the original question again, plus the reply and the doc ids
 * already shown, so the next answer can skip those properties.
 * Results are kept newest-first.
 */
export function useReportSearch(
  topK = 6,
  retrievalMode: RetrievalMode = 'auto',
  userId: string | null = null,
  reportType: string | null = null,
) {
  const storageKey = resultsStorageKey(userId)
  const [results, setResults] = useState<LookupResult[]>(() => loadStoredResults(storageKey))
  const [loadedKey, setLoadedKey] = useState(storageKey)
  const [searching, setSearching] = useState(false)

  if (loadedKey !== storageKey) {
    setLoadedKey(storageKey)
    setResults(loadStoredResults(storageKey))
  }

  const persistedKey = useRef<string | null>(null)
  useEffect(() => {
    if (typeof window === 'undefined') return
    if (persistedKey.current !== storageKey) {
      persistedKey.current = storageKey
      return
    }
    window.localStorage.setItem(storageKey, JSON.stringify(results))
    if (userId) {
      window.localStorage.removeItem(LEGACY_RESULTS_STORAGE_KEY)
      window.localStorage.removeItem(`${RESULTS_STORAGE_KEY}:guest`)
    }
  }, [results, storageKey, userId])

  const resultsRef = useRef(results)
  useEffect(() => {
    resultsRef.current = results
  }, [results])

  const search = useCallback(
    async (query: string) => {
      if (searching) return

      const id = newId()
      setSearching(true)
      setResults(prev => [
        { id, query, answer: '', sources: [], chunksUsed: 0, streaming: true },
        ...prev,
      ])

      const patch = (updater: (r: LookupResult) => LookupResult) => {
        setResults(prev => prev.map(r => (r.id === id ? updater(r) : r)))
      }

      await streamAsk(
        {
          question: query,
          top_k: topK,
          retrieval_mode: retrievalMode,
          ...(reportType ? { report_type: reportType } : {}),
        },
        {
          onToken: token => patch(r => ({ ...r, answer: r.answer + token })),
          onSources: data => patch(r => applySourceEvent(r, data)),
          onError: message =>
            patch(r => ({ ...r, answer: r.answer ? r.answer : `Error: ${message}` })),
          onDone: () => patch(r => ({ ...r, streaming: false })),
        },
      )
      setSearching(false)
    },
    [searching, topK, retrievalMode, reportType],
  )

  const followUp = useCallback(
    async (resultId: string, text: string) => {
      if (searching) return
      const prompt = text.trim()
      if (!prompt) return
      const current = resultsRef.current.find(r => r.id === resultId)
      if (!current || current.streaming || (current.followUps ?? []).some(turn => turn.streaming)) {
        return
      }

      const turnId = newId()
      const turn: FollowUpTurn = {
        id: turnId,
        prompt,
        answer: '',
        sources: [],
        chunksUsed: 0,
        streaming: true,
      }
      setSearching(true)
      setResults(prev =>
        prev.map(r =>
          r.id === resultId ? { ...r, followUps: [...(r.followUps ?? []), turn] } : r,
        ),
      )

      const patchTurn = (updater: (turn: FollowUpTurn) => FollowUpTurn) => {
        setResults(prev =>
          prev.map(r => {
            if (r.id !== resultId) return r
            return {
              ...r,
              followUps: (r.followUps ?? []).map(item => (item.id === turnId ? updater(item) : item)),
            }
          }),
        )
      }

      await streamAsk(
        {
          question: current.query,
          follow_up: prompt,
          exclude_doc_ids: shownDocIds(current),
          top_k: topK,
          retrieval_mode: retrievalMode,
          ...(reportType ? { report_type: reportType } : {}),
        },
        {
          onToken: token => patchTurn(item => ({ ...item, answer: item.answer + token })),
          onSources: data => patchTurn(item => applySourceEvent(item, data)),
          onError: message =>
            patchTurn(item => ({ ...item, answer: item.answer ? item.answer : `Error: ${message}` })),
          onDone: () => patchTurn(item => ({ ...item, streaming: false })),
        },
      )
      setSearching(false)
    },
    [searching, topK, retrievalMode, reportType],
  )

  const removeResult = useCallback((id: string) => {
    setResults(prev => prev.filter(r => r.id !== id))
  }, [])

  const clearResults = useCallback(() => {
    setResults([])
    if (typeof window !== 'undefined') {
      window.localStorage.removeItem(storageKey)
      if (userId) {
        window.localStorage.removeItem(LEGACY_RESULTS_STORAGE_KEY)
        window.localStorage.removeItem(`${RESULTS_STORAGE_KEY}:guest`)
      }
    }
  }, [storageKey, userId])

  return { results, searching, search, followUp, removeResult, clearResults }
}
