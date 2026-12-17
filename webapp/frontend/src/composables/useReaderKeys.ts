import { onMounted, onBeforeUnmount, type Ref } from 'vue'

// Keyboard paging for the paged viewers (PDF, DjVu): PgUp/PgDn and ↑/↓ scroll
// the page within the frame and turn it at the top/bottom edge, ←/→ turn it,
// Home/End jump to the top/bottom of the page, `d` and `o` toggle the two-page
// view and the odd-page side, Escape leaves Reading mode.
//
// In Reading mode the viewer fills the screen and takes the keys outright. In
// the normal view it sits on the item page among the metadata and comments, so
// it takes them only while it is the one being read: the viewer under the
// pointer, else the viewer last clicked. A click anywhere else hands the keys
// back to the page, which scrolls as usual. Both are tracked across instances,
// so with several viewers on one page (the admin upload previews) exactly one
// answers.
let hovered: object | null = null
let clicked: object | null = null

// Small step for ↑/↓: about one line, as the browser scrolls with the arrows.
const LINE = 40

export function useReaderKeys(o: {
  root: Ref<HTMLElement | null>
  scroller: Ref<HTMLElement | null>
  immersive: Ref<boolean>
  // True while a page is loading; page turns and view toggles wait, as the
  // toolbar buttons (disabled then) do.
  busy: Ref<boolean>
  nextPage: () => unknown
  prevPage: () => unknown
  toggleViewMode: () => unknown
  toggleOddSide: () => unknown
}) {
  const me = {}

  const owns = () => o.immersive.value || (hovered ?? clicked) === me

  const onPointerEnter = () => { hovered = me }
  const onPointerLeave = () => { if (hovered === me) hovered = null }
  const onDocPointerDown = (e: PointerEvent) => {
    if (o.root.value?.contains(e.target as Node)) clicked = me
    else if (clicked === me) clicked = null
  }

  const turn = (down: boolean) => {
    if (o.busy.value) return
    if (down) o.nextPage()
    else o.prevPage()
  }

  // Scroll the page within the frame by `step`; already at the edge, turn the
  // page instead (nextPage/prevPage land at the top/bottom of the new one).
  const scrollOrTurn = (down: boolean, step: number, mayTurn: boolean) => {
    const c = o.scroller.value
    if (!c) return
    const atEdge = down
      ? c.scrollTop + c.clientHeight >= c.scrollHeight - 1
      : c.scrollTop <= 0
    if (!atEdge) c.scrollBy({ top: down ? step : -step })
    else if (mayTurn) turn(down)
  }

  const onKeyDown = (e: KeyboardEvent) => {
    // Modified keys are the browser's (Alt+← is Back) or other shortcuts'.
    if (e.defaultPrevented || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return
    if (!owns()) return
    const target = e.target as HTMLElement | null
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' ||
                   target.tagName === 'SELECT' || target.isContentEditable)) return
    if (e.key === 'Escape') {
      if (!o.immersive.value) return
      e.preventDefault()
      o.immersive.value = false
      return
    }
    // Don't move the page out from under a text selection in the viewer.
    const sel = window.getSelection()
    if (sel && !sel.isCollapsed && sel.anchorNode && o.root.value?.contains(sel.anchorNode)) return

    const c = o.scroller.value
    switch (e.key) {
      case 'PageDown':
      case 'PageUp':
        e.preventDefault()
        if (c) scrollOrTurn(e.key === 'PageDown', c.clientHeight - 40, true)
        return
      // A held arrow stops at the page's edge; turning takes a fresh press.
      case 'ArrowDown':
      case 'ArrowUp':
        e.preventDefault()
        scrollOrTurn(e.key === 'ArrowDown', LINE, !e.repeat)
        return
      case 'ArrowRight':
      case 'ArrowLeft':
        e.preventDefault()
        turn(e.key === 'ArrowRight')
        return
      case 'Home':
        e.preventDefault()
        if (c) c.scrollTop = 0
        return
      case 'End':
        e.preventDefault()
        if (c) c.scrollTop = c.scrollHeight
        return
    }
    // e.code as well, so the letters work under other layouts (e.g. Russian),
    // where e.key is the Cyrillic character produced.
    if (e.key === 'd' || e.code === 'KeyD') {
      e.preventDefault()
      if (!o.busy.value) o.toggleViewMode()
    } else if (e.key === 'o' || e.code === 'KeyO') {
      e.preventDefault()
      if (!o.busy.value) o.toggleOddSide()
    }
  }

  let root: HTMLElement | null = null
  onMounted(() => {
    root = o.root.value
    root?.addEventListener('pointerenter', onPointerEnter)
    root?.addEventListener('pointerleave', onPointerLeave)
    document.addEventListener('pointerdown', onDocPointerDown, true)
    window.addEventListener('keydown', onKeyDown)
  })
  onBeforeUnmount(() => {
    root?.removeEventListener('pointerenter', onPointerEnter)
    root?.removeEventListener('pointerleave', onPointerLeave)
    root = null
    document.removeEventListener('pointerdown', onDocPointerDown, true)
    window.removeEventListener('keydown', onKeyDown)
    if (hovered === me) hovered = null
    if (clicked === me) clicked = null
  })
}
