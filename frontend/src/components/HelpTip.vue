<template>
  <button ref="button" type="button" class="help-tip" :aria-label="label + '说明'" :aria-describedby="id"
    :class="{ active: visible }" @pointerenter="enter" @pointerleave="leave" @pointerdown.stop="press"
    @focus="focus" @blur="blur" @click.stop.prevent="activate" @keydown.stop="scrollText" @keyup.stop>
    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
      <circle cx="8" cy="8" r="6.6" />
      <path d="M8 4.7v4" stroke-linecap="round" />
      <circle cx="8" cy="11.15" r=".9" fill="currentColor" stroke="none" />
    </svg>
  </button>
  <Teleport to="body">
    <div v-show="visible" :id="id" ref="tip" role="tooltip" class="help-panel"
      @pointerenter="enter" @pointerleave="leave" @click.stop @keydown="panelKeydown">
      <slot />
    </div>
  </Teleport>
</template>

<script lang="ts">
import { ref } from 'vue'

// 同一时间只显示一条说明，包括弹窗内和表格固定列的入口。
const active = ref('')
</script>

<script setup lang="ts">
import { autoUpdate, computePosition, flip, hide, offset, shift, size } from '@floating-ui/dom'
import { computed, onBeforeUnmount, useId, watch } from 'vue'

defineProps<{ label: string }>()
const id = useId()
const visible = computed(() => active.value === id)
const button = ref<HTMLButtonElement>()
const tip = ref<HTMLElement>()
let timer: number | undefined
let keyboard = false
let pointer = ''
let restoringFocus = false

function close() {
  window.clearTimeout(timer)
  keyboard = false
  if (visible.value) active.value = ''
}
function show() {
  window.clearTimeout(timer)
  active.value = id
}
function canHover(event: PointerEvent) {
  return event.pointerType === 'mouse' && window.matchMedia('(any-hover: hover)').matches
}
function enter(event: PointerEvent) {
  if (canHover(event)) show()
}
function leave(event: PointerEvent) {
  if (canHover(event) && !keyboard) timer = window.setTimeout(close, 140)
}
function press(event: PointerEvent) {
  keyboard = false
  pointer = canHover(event) ? 'mouse' : 'tap'
}
function focus() {
  if (restoringFocus || !button.value?.matches(':focus-visible')) return
  keyboard = true
  show()
}
function blur(event: FocusEvent) {
  if (keyboard && !tip.value?.contains(event.relatedTarget as Node | null)) close()
}
function activate(event: MouseEvent) {
  if (event.detail === 0) {
    keyboard = true
    show()
  } else if (pointer === 'tap') {
    if (visible.value) close()
    else show()
  }
}
function outside(event: Event) {
  const path = event.composedPath()
  if (!path.includes(button.value!) && !path.includes(tip.value!)) close()
}
function escape(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  event.preventDefault()
  event.stopPropagation()
  const fromPanel = tip.value?.contains(document.activeElement)
  close()
  if (fromPanel) returnFocus()
}
function returnFocus() {
  restoringFocus = true
  button.value?.focus()
  restoringFocus = false
}
function panelKeydown(event: KeyboardEvent) {
  if (event.key !== 'Tab') return
  const links = tip.value?.querySelectorAll('a[href]')
  if (!links?.length) return
  if (event.shiftKey && event.target === links[0]) {
    event.preventDefault()
    button.value?.focus()
  } else if (!event.shiftKey && event.target === links[links.length - 1]) {
    close()
    returnFocus()
  }
}
function scrollText(event: KeyboardEvent) {
  if (!visible.value || !tip.value) return
  const link = tip.value.querySelector<HTMLAnchorElement>('a[href]')
  if (event.key === 'Tab' && !event.shiftKey && link) {
    event.preventDefault()
    link.focus()
    return
  }
  const height = tip.value.clientHeight
  const delta = { ArrowUp: -36, ArrowDown: 36, PageUp: -height, PageDown: height }[event.key]
  if (delta) {
    event.preventDefault()
    tip.value.scrollTop += delta
  }
}

watch(visible, (open, _, cleanup) => {
  if (!open || !button.value || !tip.value) return
  const anchor = button.value
  const panel = tip.value
  panel.style.visibility = 'hidden'
  panel.scrollTop = 0
  let disposed = false
  const stop = autoUpdate(anchor, panel, async () => {
    const { x, y, middlewareData } = await computePosition(anchor, panel, {
      strategy: 'fixed', placement: 'bottom',
      middleware: [
        offset(5), flip({ padding: 10 }), shift({ padding: 10 }),
        size({ padding: 10, apply({ availableHeight }) {
          panel.style.maxHeight = Math.max(0, availableHeight) + 'px'
        } }),
        hide(),
      ],
    })
    if (disposed) return
    if (middlewareData.hide?.referenceHidden) return close()
    Object.assign(panel.style, { left: x + 'px', top: y + 'px', visibility: 'visible' })
  })
  document.addEventListener('pointerdown', outside, true)
  document.addEventListener('focusin', outside, true)
  window.addEventListener('keydown', escape, true)
  cleanup(() => {
    disposed = true
    stop()
    document.removeEventListener('pointerdown', outside, true)
    document.removeEventListener('focusin', outside, true)
    window.removeEventListener('keydown', escape, true)
  })
}, { flush: 'post' })
onBeforeUnmount(close)
</script>

<style scoped>
.help-tip {
  display: inline-grid; place-items: center; flex: none; width: 28px; height: 28px;
  margin: -3px 0; padding: 0; vertical-align: middle; border: 0; border-radius: 50%;
  background: transparent; color: #818791; cursor: help; touch-action: manipulation;
}
.help-tip svg { width: 16px; height: 16px; }
.help-tip.active, .help-tip:hover { background: #eff2f6; color: #434b54; }
.help-tip:focus-visible { outline: 2px solid #3988cc; outline-offset: -2px; }
.help-panel {
  position: fixed; z-index: 10000; top: 0; left: 0; width: min(320px, calc(100vw - 20px));
  overflow-y: auto; overscroll-behavior: contain; overflow-wrap: anywhere; white-space: normal;
  padding: 14px 16px; background: white; color: #303133; border: 1px solid #dde2ea;
  box-shadow: 0 5px 20px #1b2a4124; border-radius: 8px; font-size: 13px; line-height: 1.7; font-weight: 400;
}
.help-panel :deep(ul) { padding-left: 18px; margin: 0; }
.help-panel :deep(li + li), .help-panel :deep(div + div) { margin-top: 6px; }
</style>
