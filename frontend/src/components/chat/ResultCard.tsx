import { useRef, useState, type KeyboardEvent } from 'react'
import type { LookupResult, RetrievalDebug, Source } from '../../types'
import { SourceList } from './SourceList'

interface Props {
  result: LookupResult
  onSave: (text: string, query: string, sources: Source[]) => void
  onRemove: (id: string) => void
  onFollowUp: (resultId: string, text: string) => void
  followUpDisabled?: boolean
  showRetrievalDebug?: boolean
  canDownloadSources?: boolean
}

/** Returns the user's current selection if it falls inside `container`, else ''. */
function selectionWithin(container: HTMLElement | null): string {
  if (!container || typeof window === 'undefined') return ''
  const sel = window.getSelection()
  if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return ''
  const range = sel.getRangeAt(0)
  if (!container.contains(range.commonAncestorContainer)) return ''
  return sel.toString().trim()
}

function AnswerBlock({
  label,
  answer,
  streaming,
  sources,
  chunksUsed,
  retrievalDebug,
  showRetrievalDebug,
  canDownloadSources,
  query,
  onSave,
}: {
  label?: string
  answer: string
  streaming: boolean
  sources: Source[]
  chunksUsed: number
  retrievalDebug?: RetrievalDebug | null
  showRetrievalDebug: boolean
  canDownloadSources: boolean
  query: string
  onSave: (text: string, query: string, sources: Source[]) => void
}) {
  const answerRef = useRef<HTMLDivElement>(null)
  const [saved, setSaved] = useState(false)
  const debug = showRetrievalDebug ? retrievalDebug : null

  const handleSave = () => {
    const selected = selectionWithin(answerRef.current)
    const text = selected || answer
    if (!text.trim()) return
    onSave(text, query, sources)
    setSaved(true)
    window.setTimeout(() => setSaved(false), 1500)
  }

  return (
    <div>
      {label && (
        <div style={{ fontSize: 13, fontWeight: 600, color: 'var(--app-primary)', margin: '14px 0 8px' }}>
          {label}
        </div>
      )}
      {debug && (
        <div
          style={{
            marginBottom: 10,
            padding: '8px 10px',
            borderRadius: 6,
            border: '1px dashed var(--app-border)',
            background: 'var(--app-bg-elevated, transparent)',
            fontSize: 12,
            color: 'var(--app-text-subtle)',
            lineHeight: 1.45,
          }}
        >
          <div style={{ fontWeight: 600, color: 'var(--app-text)', marginBottom: 4 }}>
            Retrieval retried once
          </div>
          <div>
            <span style={{ opacity: 0.8 }}>Rewritten: </span>
            <code style={{ fontSize: 11, wordBreak: 'break-word' }}>{debug.rewritten_query}</code>
          </div>
        </div>
      )}
      <div
        ref={answerRef}
        style={{ fontSize: 14, lineHeight: 1.6, color: 'var(--app-text)', whiteSpace: 'pre-wrap' }}
      >
        {answer}
        {streaming && !answer && (
          <span style={{ color: 'var(--app-text-subtle)' }}>Searching reports…</span>
        )}
      </div>
      {sources.length > 0 && (
        <SourceList sources={sources} chunksUsed={chunksUsed} canDownload={canDownloadSources} />
      )}
      {!streaming && answer && (
        <div style={{ marginTop: 10 }}>
          <button
            type="button"
            onClick={handleSave}
            style={{
              background: saved ? 'var(--app-success-bg)' : 'var(--app-info-bg)',
              border: '1px solid',
              borderColor: saved ? 'var(--app-success-border)' : 'var(--app-info-border)',
              borderRadius: 6,
              padding: '4px 12px',
              cursor: 'pointer',
              fontSize: 12,
              color: saved ? 'var(--app-success)' : 'var(--app-primary)',
              fontWeight: 600,
            }}
          >
            {saved ? '✓ Saved' : '＋ Save to collection'}
          </button>
          <span style={{ marginLeft: 8, fontSize: 11, color: 'var(--app-text-subtle)' }}>
            Tip: highlight text first to save just that passage.
          </span>
        </div>
      )}
    </div>
  )
}

export function ResultCard({
  result,
  onSave,
  onRemove,
  onFollowUp,
  followUpDisabled = false,
  showRetrievalDebug = true,
  canDownloadSources = false,
}: Props) {
  const [reply, setReply] = useState('')
  const followUps = result.followUps ?? []
  const cardBusy = result.streaming || followUps.some(turn => turn.streaming)
  const showReply = !cardBusy && !!result.answer
  const replyLocked = followUpDisabled

  const send = (text: string) => {
    const prompt = text.trim()
    if (!prompt || !showReply || replyLocked) return
    onFollowUp(result.id, prompt)
    setReply('')
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      send(reply)
    }
  }

  return (
    <div
      style={{
        border: '1px solid var(--app-border)',
        borderRadius: 10,
        padding: '14px 16px',
        marginBottom: 14,
        background: 'var(--app-bg)',
      }}
    >
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12 }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: 'var(--app-primary)', marginBottom: 8 }}>
          {result.query}
          {result.corpus === 'demo' && (
            <span
              style={{
                marginLeft: 8,
                fontWeight: 500,
                fontSize: 11,
                color: 'var(--app-text-muted)',
              }}
            >
              Sample library
            </span>
          )}
          {result.corpus === 'live' && (
            <span
              style={{
                marginLeft: 8,
                fontWeight: 500,
                fontSize: 11,
                color: 'var(--app-text-muted)',
              }}
            >
              Live library
            </span>
          )}
        </div>
        <button
          type="button"
          onClick={() => onRemove(result.id)}
          title="Remove this result"
          style={{ background: 'none', border: 'none', color: 'var(--app-text-subtle)', cursor: 'pointer', fontSize: 16, lineHeight: 1, padding: 0 }}
        >
          ×
        </button>
      </div>

      <AnswerBlock
        answer={result.answer}
        streaming={result.streaming}
        sources={result.sources}
        chunksUsed={result.chunksUsed}
        retrievalDebug={result.retrievalDebug}
        showRetrievalDebug={showRetrievalDebug}
        canDownloadSources={canDownloadSources}
        query={result.query}
        onSave={onSave}
      />

      {followUps.map(turn => (
        <AnswerBlock
          key={turn.id}
          label={turn.prompt}
          answer={turn.answer}
          streaming={turn.streaming}
          sources={turn.sources}
          chunksUsed={turn.chunksUsed}
          retrievalDebug={turn.retrievalDebug}
          showRetrievalDebug={showRetrievalDebug}
          canDownloadSources={canDownloadSources}
          query={turn.prompt}
          onSave={onSave}
        />
      ))}

      {showReply && (
        <div style={{ marginTop: 12 }}>
          <div style={{ display: 'flex', gap: 8, marginBottom: 8 }}>
            <button type="button" onClick={() => send('More like these')} disabled={replyLocked} style={{ ...chipStyle, opacity: replyLocked ? 0.5 : 1 }}>
              More like these
            </button>
            <button type="button" onClick={() => send('Different properties')} disabled={replyLocked} style={{ ...chipStyle, opacity: replyLocked ? 0.5 : 1 }}>
              Different properties
            </button>
          </div>
          <div style={{ display: 'flex', gap: 8, alignItems: 'flex-end' }}>
            <textarea
              value={reply}
              onChange={e => setReply(e.target.value)}
              onKeyDown={handleKeyDown}
              rows={1}
              disabled={replyLocked}
              aria-label="Ask for more or different passages"
              placeholder="Ask for more or different passages…"
              style={{
                flex: 1,
                resize: 'none',
                borderRadius: 8,
                border: '1px solid var(--app-border)',
                padding: '6px 10px',
                fontSize: 13,
                fontFamily: 'inherit',
                outline: 'none',
              }}
            />
            <button
              type="button"
              onClick={() => send(reply)}
              disabled={replyLocked || !reply.trim()}
              style={{
                background: 'var(--app-primary)',
                color: 'var(--app-on-primary)',
                border: 'none',
                borderRadius: 8,
                padding: '6px 12px',
                cursor: 'pointer',
                fontSize: 13,
                fontWeight: 600,
                opacity: !replyLocked && reply.trim() ? 1 : 0.5,
              }}
            >
              Reply
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

const chipStyle = {
  background: 'var(--app-info-bg)',
  border: '1px solid var(--app-info-border)',
  borderRadius: 6,
  padding: '4px 10px',
  cursor: 'pointer',
  fontSize: 12,
  color: 'var(--app-primary)',
  fontWeight: 600,
} as const
