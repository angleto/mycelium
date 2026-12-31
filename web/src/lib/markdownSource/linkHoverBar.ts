import { syntaxTree } from '@codemirror/language'
import type { Extension } from '@codemirror/state'
import { EditorView, ViewPlugin } from '@codemirror/view'
import i18n from '../../i18n'
import { isAttachmentRef, openAttachmentByRef } from '../attachmentRef'
import { isExternalImageHref, previewAttachment } from '../attachmentPreview'
import { copyToClipboard } from '../clipboard'
import { HOVER_HIDE_AFTER_MS, HOVER_SHOW_AFTER_MS, placeHoverBarAtRect } from '../hoverBar'
import type { ImageUploadParent } from '../imageUpload'
import { parseMentionHref } from '../mentions'
import { openEntity, targetOfPath } from '../open'

interface LinkHit {
  from: number
  to: number
  href: string
  label: string
}

function linkAtPos(view: EditorView, pos: number): LinkHit | null {
  const { state } = view
  const tree = syntaxTree(state)
  let node = tree.resolveInner(pos, 1)
  for (let i = 0; i < 6; i += 1) {
    if (node.name === 'Link') {
      let urlNode = null
      const marks = []
      for (let c = node.firstChild; c; c = c.nextSibling) {
        if (c.name === 'URL') urlNode = c
        else if (c.name === 'LinkMark') marks.push(c)
      }
      if (!urlNode) return null
      const href = state.sliceDoc(urlNode.from, urlNode.to).trim()
      if (!href || parseMentionHref(href)) return null
      const label =
        marks.length >= 2 && marks[1].from > marks[0].to
          ? state.sliceDoc(marks[0].to, marks[1].from)
          : href
      return { from: node.from, to: node.to, href, label }
    }
    if (node.name === 'URL' && node.parent?.name !== 'Link') {
      const href = state.sliceDoc(node.from, node.to).trim()
      if (!href || parseMentionHref(href)) return null
      return { from: node.from, to: node.to, href, label: href }
    }
    if (!node.parent) break
    node = node.parent
  }
  return null
}

function copyableUrl(href: string): string {
  if (href.startsWith('/')) {
    try {
      return new URL(href, window.location.origin).href
    } catch {
      return href
    }
  }
  return href
}

/** Lightweight top-layer hover bar for markdown links and attachment links
 *  inside the CodeMirror visual editor. Strictly presentational: never
 *  mutates the document or selection. */
export function linkHoverBar(getParent: () => ImageUploadParent | undefined): Extension {
  return ViewPlugin.fromClass(
    class {
      bar: HTMLSpanElement
      previewBtn: HTMLButtonElement
      openBtn: HTMLButtonElement
      copyBtn: HTMLButtonElement
      showTimer: number | undefined
      hideTimer: number | undefined
      copyTimer: number | undefined
      active: LinkHit | null = null
      pending: LinkHit | null = null
      pointerX: number | null = null
      isOpen = false
      view: EditorView

      constructor(view: EditorView) {
        this.view = view
        this.bar = document.createElement('span')
        this.bar.setAttribute('popover', 'manual')
        this.bar.setAttribute('role', 'toolbar')
        this.bar.setAttribute('aria-label', i18n.t('eref.actions'))
        this.bar.className = 'eref__bar'

        this.previewBtn = document.createElement('button')
        this.previewBtn.type = 'button'
        this.previewBtn.className = 'btn--ghost btn--sm eref__btn'
        this.previewBtn.setAttribute('aria-label', i18n.t('eref.preview'))
        this.previewBtn.title = i18n.t('eref.preview')
        this.previewBtn.innerHTML = '<span aria-hidden="true">👁</span>'
        this.previewBtn.addEventListener('click', this.onPreview)

        this.openBtn = document.createElement('button')
        this.openBtn.type = 'button'
        this.openBtn.className = 'btn--ghost btn--sm eref__btn'
        this.openBtn.setAttribute('aria-label', i18n.t('eref.openLink'))
        this.openBtn.title = i18n.t('eref.openLink')
        this.openBtn.innerHTML = '<span aria-hidden="true">↗</span>'
        this.openBtn.addEventListener('click', this.onOpen)

        this.copyBtn = document.createElement('button')
        this.copyBtn.type = 'button'
        this.copyBtn.className = 'btn--ghost btn--sm eref__btn'
        this.copyBtn.setAttribute('aria-label', i18n.t('eref.copyLink'))
        this.copyBtn.title = i18n.t('eref.copyLink')
        this.copyBtn.innerHTML = '<span aria-hidden="true">⧉</span>'
        this.copyBtn.addEventListener('click', this.onCopy)

        this.bar.append(this.previewBtn, this.openBtn, this.copyBtn)
        this.bar.addEventListener('pointerenter', this.cancelHide)
        this.bar.addEventListener('pointerleave', this.scheduleHide)
        view.dom.appendChild(this.bar)

        view.contentDOM.addEventListener('pointermove', this.onPointerMove)
        view.contentDOM.addEventListener('pointerleave', this.scheduleHide)
        window.addEventListener('scroll', this.reposition, true)
      }

      onPreview = (e: MouseEvent) => {
        e.preventDefault()
        const hit = this.active
        if (!hit) return
        const { href, label } = hit
        const rawHref = href
        const parent = getParent()
        this.hideNow()
        if (isAttachmentRef(href, parent)) {
          previewAttachment({ kind: 'attachment', href, parent, filename: label })
          return
        }
        const entity = targetOfPath(rawHref)
        if (entity) {
          openEntity(entity)
          return
        }
        if (isExternalImageHref(rawHref)) {
          previewAttachment({ kind: 'external-image', href: rawHref, title: label })
        }
      }

      onOpen = (e: MouseEvent) => {
        e.preventDefault()
        const hit = this.active
        if (!hit) return
        const { href, label } = hit
        const rawHref = href
        const parent = getParent()
        this.hideNow()
        if (isAttachmentRef(href, parent)) {
          void openAttachmentByRef(href, parent, label)
        } else if (!rawHref.startsWith('#')) {
          window.open(rawHref, '_blank', 'noopener,noreferrer')
        }
      }

      onCopy = (e: MouseEvent) => {
        e.preventDefault()
        const hit = this.active
        if (!hit) return
        void copyToClipboard(copyableUrl(hit.href), i18n.t('common.copyManual')).then((ok) => {
          this.copyBtn.innerHTML = `<span aria-hidden="true">${ok ? '✓' : '✕'}</span>`
          this.copyBtn.title = i18n.t(ok ? 'eref.copied' : 'eref.copyFailed')
          window.clearTimeout(this.copyTimer)
          this.copyTimer = window.setTimeout(() => {
            this.copyBtn.innerHTML = '<span aria-hidden="true">⧉</span>'
            this.copyBtn.title = i18n.t('eref.copyLink')
          }, 1500)
        })
      }

      cancelHide = () => {
        window.clearTimeout(this.hideTimer)
      }

      scheduleHide = () => {
        window.clearTimeout(this.showTimer)
        window.clearTimeout(this.hideTimer)
        this.hideTimer = window.setTimeout(() => this.hideNow(), HOVER_HIDE_AFTER_MS)
      }

      hideNow() {
        this.isOpen = false
        this.active = null
        this.pending = null
        this.bar.classList.remove('eref__bar--open')
        if (typeof this.bar.hidePopover === 'function' && this.bar.matches(':popover-open')) {
          this.bar.hidePopover()
        }
      }

      rectFor(hit: LinkHit): DOMRect | null {
        const start = this.view.coordsAtPos(hit.from)
        const end = this.view.coordsAtPos(hit.to)
        if (!start) return null
        const top = start.top
        const bottom = end ? Math.max(start.bottom, end.bottom) : start.bottom
        const left = start.left
        const right = end ? Math.max(start.right, end.right) : start.right
        return new DOMRect(left, top, Math.max(1, right - left), Math.max(1, bottom - top))
      }

      reposition = () => {
        if (!this.isOpen || !this.active) return
        const rect = this.rectFor(this.active)
        if (!rect) return
        placeHoverBarAtRect(rect, this.bar, this.pointerX)
      }

      showFor(hit: LinkHit) {
        this.active = hit
        this.isOpen = true
        const parent = getParent()
        const isAtt = isAttachmentRef(hit.href, parent)
        const entity = !isAtt ? targetOfPath(hit.href) : null
        const isExtImg = !isAtt && !entity && isExternalImageHref(hit.href)
        this.previewBtn.hidden = !(isAtt || entity || isExtImg)
        this.openBtn.hidden = Boolean(entity)
        this.copyBtn.innerHTML = '<span aria-hidden="true">⧉</span>'
        this.copyBtn.title = `${i18n.t('eref.copyLink')}: ${hit.href}`
        this.bar.classList.add('eref__bar--open')
        if (typeof this.bar.showPopover === 'function' && !this.bar.matches(':popover-open')) {
          this.bar.showPopover()
        }
        this.reposition()
      }

      onPointerMove = (e: PointerEvent) => {
        if (e.pointerType === 'touch') return
        this.pointerX = e.clientX
        const pos = this.view.posAtCoords({ x: e.clientX, y: e.clientY })
        if (pos === null) {
          this.scheduleHide()
          return
        }
        const hit = linkAtPos(this.view, pos)
        if (!hit) {
          this.scheduleHide()
          return
        }
        window.clearTimeout(this.hideTimer)
        if (this.isOpen && this.active?.from === hit.from && this.active?.href === hit.href) {
          return
        }
        if (this.pending?.from === hit.from && this.pending?.href === hit.href) {
          return
        }
        this.pending = hit
        window.clearTimeout(this.showTimer)
        this.showTimer = window.setTimeout(() => {
          this.showFor(hit)
        }, HOVER_SHOW_AFTER_MS)
      }

      destroy() {
        window.clearTimeout(this.showTimer)
        window.clearTimeout(this.hideTimer)
        window.clearTimeout(this.copyTimer)
        this.view.contentDOM.removeEventListener('pointermove', this.onPointerMove)
        this.view.contentDOM.removeEventListener('pointerleave', this.scheduleHide)
        this.bar.removeEventListener('pointerenter', this.cancelHide)
        this.bar.removeEventListener('pointerleave', this.scheduleHide)
        this.previewBtn.removeEventListener('click', this.onPreview)
        this.openBtn.removeEventListener('click', this.onOpen)
        this.copyBtn.removeEventListener('click', this.onCopy)
        window.removeEventListener('scroll', this.reposition, true)
        this.bar.remove()
      }
    },
  )
}
