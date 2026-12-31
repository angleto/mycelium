import { classifyAttachmentRef, ensureAttachmentManifest, resolveAttachmentName } from './attachmentManifest'
import { isAttachmentHref, openAttachmentByRef } from './attachmentRef'
import type { ImageUploadParent } from './imageUpload'

// Host-level in-app preview dispatcher for attachment links and external images
// referenced inside markdown (both the read view and the visual editor).
// Mounted once in AppShell via AttachmentPreviewModal.

export type PreviewRequest =
  | { kind: 'attachment'; href: string; parent?: ImageUploadParent; filename?: string }
  | { kind: 'external-image'; href: string; title?: string }

type Previewer = (req: PreviewRequest) => void
let hostPreviewer: Previewer | null = null

export function setAttachmentPreviewer(fn: Previewer | null): void {
  hostPreviewer = fn
}

const EXTERNAL_IMAGE_RE = /^https?:\/\/.+\.(png|jpe?g|gif|webp|avif|svg|bmp|ico)(?:[?#]|$)/i

export function isExternalImageHref(href: string): boolean {
  return EXTERNAL_IMAGE_RE.test(href.trim())
}

/** Resolve an attachment ref (canonical `/attachments/<id>/download` or bare
 *  filename against `parent`'s manifest) to a fetchable href, or null. */
export async function resolveAttachmentHref(
  rawHref: string,
  parent?: ImageUploadParent,
): Promise<string | null> {
  if (isAttachmentHref(rawHref)) return rawHref
  if (!parent || classifyAttachmentRef(rawHref) !== 'name') return null
  let resolved = resolveAttachmentName(parent, rawHref)
  if (!resolved) {
    await ensureAttachmentManifest(parent)
    resolved = resolveAttachmentName(parent, rawHref)
  }
  return resolved ?? null
}

/** Open an in-app preview lightbox if mounted, falling back to opening/downloading. */
export function previewAttachment(req: PreviewRequest): void {
  if (hostPreviewer) {
    hostPreviewer(req)
    return
  }
  if (req.kind === 'external-image') {
    window.open(req.href, '_blank', 'noopener,noreferrer')
    return
  }
  void openAttachmentByRef(req.href, req.parent, req.filename)
}
