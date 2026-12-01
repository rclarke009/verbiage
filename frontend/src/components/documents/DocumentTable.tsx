import type { DocumentSummary } from '../../types'
import { REPORT_TYPE_OPTIONS } from '../../lib/reportType'

interface Props {
  documents: DocumentSummary[]
  onDelete: (docId: string) => void
  deleting: string | null
  onReportTypeChange: (docId: string, reportType: string | null) => void
  updatingType: string | null
}

function sourceLabel(doc: DocumentSummary): string {
  const s = (doc.source || '').toLowerCase()
  if (s.includes('drive') || s.includes('google')) return 'Drive'
  if (doc.source) return 'Stored'
  return '—'
}

export function DocumentTable({
  documents,
  onDelete,
  deleting,
  onReportTypeChange,
  updatingType,
}: Props) {
  if (!documents.length) {
    return <p style={{ color: 'var(--app-text-subtle)', fontSize: 14 }}>No documents in the index yet.</p>
  }

  return (
    <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
      <thead>
        <tr style={{ background: 'var(--app-surface)', textAlign: 'left' }}>
          {['Title / ID', 'Type', 'Source', 'Chunks', 'Embed model', 'Updated', ''].map(h => (
            <th
              key={h}
              style={{ padding: '8px 10px', borderBottom: '1px solid var(--app-border)', fontWeight: 600 }}
            >
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {documents.map(doc => {
          const label = doc.title?.trim() || doc.doc_id
          const ts = doc.source_modified_at ?? doc.created_at
          return (
            <tr key={doc.doc_id} style={{ borderBottom: '1px solid var(--app-border)' }}>
              <td style={{ padding: '8px 10px', maxWidth: 280 }}>
                <span>{label}</span>
                {doc.source_url && (
                  <a
                    href={doc.source_url}
                    target="_blank"
                    rel="noreferrer"
                    style={{ marginLeft: 8, fontSize: 11, color: 'var(--app-primary)' }}
                  >
                    link
                  </a>
                )}
                <div style={{ fontSize: 11, color: 'var(--app-text-muted)' }}>{doc.doc_id}</div>
                {doc.source_filename && doc.source_filename !== label && (
                  <div style={{ fontSize: 11, color: 'var(--app-text-muted)' }}>{doc.source_filename}</div>
                )}
              </td>
              <td style={{ padding: '8px 10px' }}>
                <select
                  aria-label={`Report type for ${label}`}
                  value={doc.report_type ?? ''}
                  disabled={updatingType === doc.doc_id}
                  onChange={e => onReportTypeChange(doc.doc_id, e.target.value || null)}
                  style={{
                    border: '1px solid var(--app-border)',
                    borderRadius: 4,
                    padding: '2px 6px',
                    fontSize: 12,
                    color: 'var(--app-text)',
                    background: 'var(--app-surface)',
                  }}
                >
                  <option value="">Untyped</option>
                  {REPORT_TYPE_OPTIONS.map(option => (
                    <option key={option.id} value={option.id}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </td>
              <td style={{ padding: '8px 10px', color: 'var(--app-text-muted)' }}>{sourceLabel(doc)}</td>
              <td style={{ padding: '8px 10px' }}>{doc.num_chunks}</td>
              <td style={{ padding: '8px 10px', color: 'var(--app-text-muted)', fontSize: 11 }}>
                {doc.embedding_model || '—'}
              </td>
              <td style={{ padding: '8px 10px', color: 'var(--app-text-muted)', fontSize: 11 }}>
                {typeof ts === 'number' ? new Date(ts * 1000).toLocaleDateString() : '—'}
              </td>
              <td style={{ padding: '8px 10px' }}>
                <button
                  type="button"
                  onClick={() => onDelete(doc.doc_id)}
                  disabled={deleting === doc.doc_id}
                  style={{
                    background: 'none',
                    border: '1px solid var(--app-danger)',
                    color: 'var(--app-danger)',
                    borderRadius: 4,
                    padding: '2px 8px',
                    cursor: 'pointer',
                    fontSize: 11,
                    opacity: deleting === doc.doc_id ? 0.5 : 1,
                  }}
                >
                  {deleting === doc.doc_id ? '…' : 'Delete'}
                </button>
              </td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}
