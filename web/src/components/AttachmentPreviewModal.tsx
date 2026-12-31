import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { authFetch } from '../api/client'
import { attachmentBlob } from '../lib/attachmentBlob'
import { attachmentKind } from '../lib/attachmentKind'
import {
  resolveAttachmentHref,
  setAttachmentPreviewer,
  type PreviewRequest,
} from '../lib/attachmentPreview'
import { downloadUrl } from '../lib/downloadFile'
import { useMediaQuery, MOBILE_QUERY } from '../lib/useMediaQuery'
import { ImageViewer } from './ImageViewer'

const MAX_PREVIEW_BYTES = 50 * 1024 * 1024
const TEXT_PREVIEW_MAX_CHARS = 256 * 1024

type PreviewState =
  | { kind: 'image'; url: string; name: string; owned: boolean }
  | { kind: 'pdf'; url: string; name: string; owned: true }
  | { kind: 'audio'; url: string; name: string; owned: true }
  | { kind: 'video'; url: string; name: string; owned: true }
  | { kind: 'text'; text: string; name: string; truncated: boolean }
  | { kind: 'unsupported'; url: string; name: string; owned: true }
  | { kind: 'loading'; name: string }
  | { kind: 'error'; name: string; message: string }
  | { kind: 'too-large'; name: string }

/** Global lightbox for previewing attachment links and external images clicked
 *  from Markdown hover bars (read view or visual editor). Mounted once in AppShell. */
export function AttachmentPreviewModal() {
  const { t } = useTranslation()
  const isMobile = useMediaQuery(MOBILE_QUERY)
  const [preview, setPreview] = useState<PreviewState | null>(null)

  const close = useCallback(() => {
    setPreview((p) => {
      if (p && 'owned' in p && p.owned) URL.revokeObjectURL(p.url)
      return null
    })
  }, [])

  useEffect(() => {
    let activeReq = 0
    const open = (req: PreviewRequest) => {
      const myReq = ++activeReq
      if (req.kind === 'external-image') {
        setPreview({
          kind: 'image',
          url: req.href,
          name: req.title || req.href,
          owned: false,
        })
        return
      }
      const fallbackName = req.filename || req.href
      setPreview({ kind: 'loading', name: fallbackName })
      void (async () => {
        try {
          const href = await resolveAttachmentHref(req.href, req.parent)
          if (myReq !== activeReq) return
          if (!href) {
            setPreview({
              kind: 'error',
              name: fallbackName,
              message: t('attach.previewError'),
            })
            return
          }
          const res = await authFetch(href)
          if (myReq !== activeReq) return
          if (!res.ok) {
            setPreview({
              kind: 'error',
              name: fallbackName,
              message: `HTTP ${res.status}`,
            })
            return
          }
          const lenHeader = Number(res.headers.get('content-length') || '0')
          if (Number.isFinite(lenHeader) && lenHeader > MAX_PREVIEW_BYTES) {
            setPreview({ kind: 'too-large', name: fallbackName })
            return
          }
          const mime = res.headers.get('content-type') || ''
          const kind = attachmentKind(mime, fallbackName)
          if (kind === 'text') {
            const raw = await res.text()
            if (myReq !== activeReq) return
            const truncated = raw.length > TEXT_PREVIEW_MAX_CHARS
            setPreview({
              kind: 'text',
              name: fallbackName,
              text: truncated ? raw.slice(0, TEXT_PREVIEW_MAX_CHARS) : raw,
              truncated,
            })
            return
          }
          const blob = await attachmentBlob(res)
          if (myReq !== activeReq) return
          if (blob.size > MAX_PREVIEW_BYTES) {
            setPreview({ kind: 'too-large', name: fallbackName })
            return
          }
          const url = URL.createObjectURL(blob)
          if (kind === 'image' || kind === 'pdf' || kind === 'audio' || kind === 'video') {
            setPreview({ kind, url, name: fallbackName, owned: true })
          } else {
            setPreview({ kind: 'unsupported', url, name: fallbackName, owned: true })
          }
        } catch (err) {
          if (myReq !== activeReq) return
          setPreview({
            kind: 'error',
            name: fallbackName,
            message: err instanceof Error ? err.message : String(err),
          })
        }
      })()
    }
    setAttachmentPreviewer(open)
    return () => {
      activeReq += 1
      setAttachmentPreviewer(null)
    }
  }, [t])

  useEffect(() => {
    if (!preview) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      e.preventDefault()
      close()
    }
    document.addEventListener('keydown', onKey, true)
    return () => document.removeEventListener('keydown', onKey, true)
  }, [preview, close])

  if (!preview) return null

  if (preview.kind === 'image') {
    return (
      <ImageViewer
        src={preview.url}
        title={preview.name}
        downloads={[
          {
            label: t('attach.download'),
            run: () => downloadUrl(preview.url, preview.name),
          },
        ]}
        onClose={close}
      />
    )
  }

  return (
    <div
      className="lightbox"
      role="dialog"
      aria-modal="true"
      aria-label={preview.name}
      onClick={close}
    >
      <button
        type="button"
        className="lightbox__close"
        aria-label={t('attach.close')}
        onClick={close}
      >
        ✕
      </button>
      {preview.kind === 'pdf' && !isMobile && (
        <iframe
          src={preview.url}
          title={preview.name}
          className="lightbox__pdf"
          onClick={(e) => e.stopPropagation()}
        />
      )}
      {preview.kind === 'pdf' && isMobile && (
        <div className="lightbox__panel" onClick={(e) => e.stopPropagation()}>
          <p>
            <strong>{t('attach.pdfMobileTitle')}</strong>
          </p>
          <p className="hint">{t('attach.pdfMobileHint')}</p>
          <a
            href={preview.url}
            target="_blank"
            rel="noreferrer noopener"
            className="btn--sm"
          >
            {t('attach.pdfOpenInNewTab')}
          </a>
          <button type="button" className="btn--sm btn--ghost" onClick={close}>
            {t('attach.close')}
          </button>
        </div>
      )}
      {preview.kind === 'audio' && (
        <div className="lightbox__panel" onClick={(e) => e.stopPropagation()}>
          <p>
            <strong>{preview.name}</strong>
          </p>
          <audio src={preview.url} controls autoPlay />
          <button type="button" className="btn--sm btn--ghost" onClick={close}>
            {t('attach.close')}
          </button>
        </div>
      )}
      {preview.kind === 'video' && (
        <div
          className="lightbox__panel lightbox__panel--video"
          onClick={(e) => e.stopPropagation()}
        >
          <video src={preview.url} controls autoPlay className="lightbox__video" />
        </div>
      )}
      {preview.kind === 'text' && (
        <div
          className="lightbox__panel lightbox__panel--text"
          onClick={(e) => e.stopPropagation()}
        >
          <p>
            <strong>{preview.name}</strong>
          </p>
          <pre className="lightbox__text">{preview.text}</pre>
          {preview.truncated && <p className="hint">{t('attach.textTruncated')}</p>}
          <button type="button" className="btn--sm" onClick={close}>
            {t('attach.close')}
          </button>
        </div>
      )}
      {preview.kind === 'unsupported' && (
        <div className="lightbox__panel" onClick={(e) => e.stopPropagation()}>
          <p>
            <strong>{preview.name}</strong>
          </p>
          <button
            type="button"
            className="btn--sm"
            onClick={() => downloadUrl(preview.url, preview.name)}
          >
            {t('attach.download')}
          </button>
          <button type="button" className="btn--sm btn--ghost" onClick={close}>
            {t('attach.close')}
          </button>
        </div>
      )}
      {preview.kind === 'loading' && (
        <div className="lightbox__panel" onClick={(e) => e.stopPropagation()}>
          <p>{t('attach.previewLoading')}</p>
        </div>
      )}
      {preview.kind === 'error' && (
        <div className="lightbox__panel" onClick={(e) => e.stopPropagation()}>
          <p className="err">{t('attach.previewError')}</p>
          <p className="hint">{preview.message}</p>
          <button type="button" className="btn--sm" onClick={close}>
            {t('attach.close')}
          </button>
        </div>
      )}
      {preview.kind === 'too-large' && (
        <div className="lightbox__panel" onClick={(e) => e.stopPropagation()}>
          <p>{t('attach.previewTooLarge')}</p>
          <button type="button" className="btn--sm" onClick={close}>
            {t('attach.close')}
          </button>
        </div>
      )}
    </div>
  )
}
