import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { extname } from 'node:path'
import test from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'

const require = createRequire(import.meta.url)
const { parse, compileScript, compileTemplate, compileStyle } = require('vue/compiler-sfc')
const sourceRoot = new URL('../src/', import.meta.url)
const moduleUrls = new Map()

async function compileModuleUrl(url) {
  if (moduleUrls.has(url.href)) return moduleUrls.get(url.href)
  let source = await readFile(url, 'utf8')
  if (url.pathname.endsWith('.vue')) {
    const { descriptor } = parse(source, { filename: url.pathname })
    const script = compileScript(descriptor, { id: url.pathname, genDefaultAs: '__component' })
    const template = compileTemplate({
      source: descriptor.template?.content || '',
      filename: url.pathname,
      id: url.pathname,
      compilerOptions: { bindingMetadata: script.bindings },
    })
    if (template.errors.length) throw new Error(template.errors.join('\n'))
    source = `${script.content}\n${template.code}\n__component.render = render\nexport default __component`
  }
  let { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
  })
  const specifiers = [
    ...new Set([...outputText.matchAll(/from\s+['"]([^'"]+)['"]/g)].map(match => match[1])),
  ]
  for (const specifier of specifiers) {
    let target
    if (specifier.startsWith('@/') || specifier.startsWith('.')) {
      let path = specifier.startsWith('@/')
        ? new URL(specifier.slice(2), sourceRoot)
        : new URL(specifier, url)
      if (!extname(path.pathname)) path = new URL(`${path.href}.ts`)
      target = await compileModuleUrl(path)
    } else {
      target = import.meta.resolve(specifier)
    }
    outputText = outputText
      .replaceAll(`'${specifier}'`, JSON.stringify(target))
      .replaceAll(`"${specifier}"`, JSON.stringify(target))
  }
  const compiled = `data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`
  moduleUrls.set(url.href, compiled)
  return compiled
}

function createDomEnvironment() {
  const prevDoc = globalThis.document
  const prevWin = globalThis.window
  const prevStorage = globalThis.localStorage
  const prevFetch = globalThis.fetch
  const captureListeners = new Map()
  const bubbleListeners = new Map()
  const store = new Map()
  const focusHistory = []

  globalThis.localStorage = {
    getItem: key => store.get(key) ?? null,
    setItem: (key, val) => store.set(key, String(val)),
    removeItem: key => store.delete(key),
  }
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({ presets: [] }),
  })
  globalThis.document = {
    activeElement: null,
    addEventListener() {},
    removeEventListener() {},
  }
  globalThis.window = {
    localStorage: globalThis.localStorage,
    addEventListener(type, fn, options) {
      const capture = options === true || Boolean(options?.capture)
      const map = capture ? captureListeners : bubbleListeners
      if (!map.has(type)) map.set(type, new Set())
      map.get(type).add(fn)
    },
    removeEventListener(type, fn, options) {
      const capture = options === true || Boolean(options?.capture)
      const map = capture ? captureListeners : bubbleListeners
      map.get(type)?.delete(fn)
    },
    dispatchKeydown(key) {
      let defaultPrevented = false
      let propagationStopped = false
      let immediateStopped = false
      const event = {
        key,
        get defaultPrevented() {
          return defaultPrevented
        },
        preventDefault() {
          defaultPrevented = true
        },
        stopPropagation() {
          propagationStopped = true
        },
        stopImmediatePropagation() {
          propagationStopped = true
          immediateStopped = true
        },
      }
      for (const fn of [...(captureListeners.get('keydown') || [])]) {
        fn(event)
        if (immediateStopped) break
      }
      if (!propagationStopped) {
        for (const fn of [...(bubbleListeners.get('keydown') || [])]) {
          fn(event)
          if (immediateStopped) break
        }
      }
      return event
    },
  }

  return {
    focusHistory,
    cleanup() {
      globalThis.document = prevDoc
      globalThis.window = prevWin
      globalThis.localStorage = prevStorage
      globalThis.fetch = prevFetch
    },
  }
}

function mountWithBodyPortal(t, setupRender, env) {
  function makeNode(tag) {
    const elListeners = new Map()
    const node = {
      tag,
      children: [],
      props: {},
      value: '',
      parent: null,
      addEventListener(type, fn) {
        if (!elListeners.has(type)) elListeners.set(type, new Set())
        elListeners.get(type).add(fn)
      },
      removeEventListener(type, fn) {
        elListeners.get(type)?.delete(fn)
      },
      getRootNode() {
        return globalThis.document
      },
      focus() {
        env.focusHistory.push(node)
        globalThis.document.activeElement = node
      },
    }
    return node
  }

  const body = makeNode('body')
  const root = makeNode('root')

  const renderer = vue.createRenderer({
    createElement: tag => makeNode(tag),
    createText: text => ({ text }),
    createComment: text => ({ comment: text }),
    setText(node, text) {
      node.text = text
    },
    setElementText(node, text) {
      node.text = text
      node.children = []
    },
    patchProp(node, name, _prev, value) {
      node.props[name] = value
    },
    insert(node, parent, anchor = null) {
      if (node.parent) {
        const oldIdx = node.parent.children.indexOf(node)
        if (oldIdx >= 0) node.parent.children.splice(oldIdx, 1)
      }
      node.parent = parent
      parent.children ??= []
      const idx = anchor ? parent.children.indexOf(anchor) : -1
      if (idx < 0) parent.children.push(node)
      else parent.children.splice(idx, 0, node)
    },
    remove(node) {
      const idx = node.parent?.children.indexOf(node) ?? -1
      if (idx >= 0) node.parent.children.splice(idx, 1)
    },
    parentNode: node => node.parent ?? null,
    nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
    querySelector: selector => (selector === 'body' ? body : null),
  })

  const app = renderer.createApp({ setup: setupRender })
  app.mount(root)
  t.after(() => {
    app.unmount()
    env.cleanup()
  })

  function findAll(predicate, start, acc = []) {
    if (predicate(start)) acc.push(start)
    for (const ch of start.children || []) findAll(predicate, ch, acc)
    return acc
  }

  return { root, body, findAll }
}

const hasClass = (node, cls) =>
  typeof node.props?.class === 'string' && node.props.class.split(/\s+/).includes(cls)

test('EnvPresetManager teleports to document.body and escapes parent modal container', async t => {
  const env = createDomEnvironment()
  const { default: EnvPresetManager } = await import(
    await compileModuleUrl(new URL('../src/components/EnvPresetManager.vue', import.meta.url))
  )

  const visible = vue.ref(false)
  const selected = vue.ref('none')
  let parentModalClosed = 0

  // Simulate Create New Session (.modal-overlay > .modal) wrapping EnvPresetManager
  const { root, body, findAll } = mountWithBodyPortal(
    t,
    () => {
      const onParentKeydown = event => {
        if (event.key === 'Escape' && !event.defaultPrevented) {
          parentModalClosed += 1
        }
      }
      globalThis.window.addEventListener('keydown', onParentKeydown)
      return () =>
        vue.h('div', { class: 'modal-overlay', onClick: () => { parentModalClosed += 1 } }, [
          vue.h('div', { class: 'modal' }, [
            vue.h(EnvPresetManager, {
              visible: visible.value,
              modelValue: selected.value,
              'onUpdate:modelValue': val => { selected.value = val },
              onClose: () => { visible.value = false },
            }),
          ]),
        ])
    },
    env,
  )

  // Closed initially: nothing rendered in body
  assert.equal(findAll(n => hasClass(n, 'env-manage-overlay'), body).length, 0)

  // Open Manage Environment Presets inside the parent modal
  visible.value = true
  await vue.nextTick()
  await vue.nextTick()

  // Overlay and modal are mounted inside <body>, NOT inside the parent .modal tree
  const bodyOverlays = findAll(n => hasClass(n, 'env-manage-overlay'), body)
  const rootOverlays = findAll(n => hasClass(n, 'env-manage-overlay'), root)
  assert.equal(bodyOverlays.length, 1, 'EnvPresetManager overlay must mount in document.body')
  assert.equal(rootOverlays.length, 0, 'EnvPresetManager overlay must not stay inside parent .modal')

  const envModal = findAll(n => hasClass(n, 'env-manage-modal'), body)[0]
  assert.ok(envModal, 'env-manage-modal rendered inside body portal')
  assert.equal(envModal.props.role, 'dialog')
  assert.equal(envModal.props['aria-modal'], 'true')
  assert.equal(globalThis.document.activeElement, envModal, 'opening focuses the dialog container')

  // Pressing Escape closes ONLY EnvPresetManager; parent modal stays open
  const escEvent = globalThis.window.dispatchKeydown('Escape')
  await vue.nextTick()
  assert.equal(escEvent.defaultPrevented, true)
  assert.equal(visible.value, false, 'Escape closes EnvPresetManager')
  assert.equal(parentModalClosed, 0, 'Escape while EnvPresetManager is open must not close parent Create New Session modal')

  // Re-open and click the child backdrop overlay: closes ONLY EnvPresetManager
  visible.value = true
  await vue.nextTick()
  const overlayNode = findAll(n => hasClass(n, 'env-manage-overlay'), body)[0]
  let stopped = false
  overlayNode.props.onClick({
    target: overlayNode,
    currentTarget: overlayNode,
    stopPropagation() {
      stopped = true
    },
  })
  await vue.nextTick()
  assert.equal(stopped, true, 'backdrop click stops propagation')
  assert.equal(visible.value, false, 'backdrop click closes EnvPresetManager')
  assert.equal(parentModalClosed, 0, 'backdrop click must not close parent modal')

  // Now that EnvPresetManager is closed, pressing Escape reaches the parent modal
  globalThis.window.dispatchKeydown('Escape')
  assert.equal(parentModalClosed, 1, 'Escape closes parent modal once child modal is closed')
})

test('lazy-mounted EnvPresetManager (v-if + visible=true) loads preset draft and binds Escape immediately', async t => {
  const env = createDomEnvironment()
  const { default: EnvPresetManager } = await import(
    await compileModuleUrl(new URL('../src/components/EnvPresetManager.vue', import.meta.url))
  )

  const open = vue.ref(true)
  const { body, findAll } = mountWithBodyPortal(
    t,
    () => () =>
      open.value
        ? vue.h(EnvPresetManager, {
            visible: true,
            modelValue: 'none',
            onClose: () => { open.value = false },
          })
        : null,
    env,
  )
  await vue.nextTick()
  await vue.nextTick()

  const nameInput = findAll(n => n.props?.id === 'env-preset-name-input', body)[0]
  assert.ok(nameInput, 'preset name input is rendered when lazily mounted with visible=true')
  assert.equal(nameInput.value, 'No custom env', 'immediate watcher populates selected preset draft on mount')

  globalThis.window.dispatchKeydown('Escape')
  await vue.nextTick()
  assert.equal(open.value, false, 'Escape closes lazy-mounted EnvPresetManager')
})

test('nested modal stacking, portal wiring, and responsive width contracts hold across modal surfaces', async () => {
  const envPresetManager = await readFile(new URL('../src/components/EnvPresetManager.vue', import.meta.url), 'utf8')
  const sessionCreator = await readFile(new URL('../src/features/terminal/components/SessionCreator.vue', import.meta.url), 'utf8')
  const sessionCreatorCss = await readFile(new URL('../src/features/terminal/styles/session-creator.css', import.meta.url), 'utf8')
  const tabActionsMenu = await readFile(new URL('../src/features/terminal/components/TabActionsMenu.vue', import.meta.url), 'utf8')
  const taskEditDialog = await readFile(new URL('../src/features/workspace/components/TaskEditDialog.vue', import.meta.url), 'utf8')
  const artifactPreviews = await readFile(new URL('../src/features/workspace/components/ArtifactPreviewDialogs.vue', import.meta.url), 'utf8')

  // 1. EnvPresetManager teleports to body, stacks above all parent modals (z-index 1200),
  //    and caps min-width at min(640px, 100%) so narrow viewports never clip horizontally.
  assert.match(envPresetManager, /<Teleport to="body">\s*<div\s+v-if="visible"\s+class="modal-overlay env-manage-overlay"/)
  assert.match(envPresetManager, /\.modal-overlay \{[\s\S]*?z-index: 1200;/)
  assert.match(envPresetManager, /\.modal \{[\s\S]*?min-width: min\(640px, 100%\);[\s\S]*?width: min\(800px, 100%\);/)

  // 2. SessionCreator Escape handler closes nested file browser or cwd dropdown before the session modal.
  assert.match(
    sessionCreator,
    /function handleModalKeydown\(event: KeyboardEvent\) \{[\s\S]*?if \(showFileBrowser\.value\) \{[\s\S]*?showFileBrowser\.value = false[\s\S]*?return[\s\S]*?\}[\s\S]*?if \(cwdDropdownOpen\.value\) \{[\s\S]*?cwdDropdownOpen\.value = false[\s\S]*?return[\s\S]*?\}[\s\S]*?if \(showModal\.value\) \{[\s\S]*?closeCreateModal\(\)/,
  )
  assert.match(sessionCreatorCss, /\.modal \{[\s\S]*?min-width: min\(400px, 100%\);/)
  assert.match(sessionCreatorCss, /\.file-browser-modal \{[\s\S]*?min-width: min\(500px, 100%\);/)

  // 3. TabActionsMenu teleports all three overlays (popover, delete confirm, and Switch Env modal) to body.
  assert.equal((tabActionsMenu.match(/<Teleport to="body">/g) || []).length, 3)
  assert.match(tabActionsMenu, /<Teleport to="body">\s*<div\s+v-if="showSwitchEnv"\s+class="tam-overlay"/)

  // 4. TaskEditDialog stacks above teleported TaskDetailDialog (z-index 1000) when opened from task detail.
  assert.match(taskEditDialog, /class="workspace-modal-overlay task-edit-modal-overlay"/)
  assert.match(taskEditDialog, /\.task-edit-modal-overlay \{\s*z-index: 1050;\s*\}/)

  // 5. ArtifactPreviewDialogs imports shared-dialogs.css before its own overrides so 960px width and 1400/1450 z-index win.
  const sharedDialogsIdx = artifactPreviews.indexOf('shared-dialogs.css')
  const markdownOverlayIdx = artifactPreviews.indexOf('.markdown-preview-modal-overlay')
  assert.ok(sharedDialogsIdx > 0 && sharedDialogsIdx < markdownOverlayIdx)
  const { descriptor } = parse(artifactPreviews)
  const compiledStyles = (
    await Promise.all(
      descriptor.styles.map(style =>
        style.src
          ? readFile(new URL(style.src, new URL('../src/features/workspace/components/ArtifactPreviewDialogs.vue', import.meta.url)), 'utf8')
          : style.content,
      ),
    )
  ).join('\n')
  const compiled = compileStyle({
    source: compiledStyles,
    filename: 'ArtifactPreviewDialogs.css',
    id: 'data-v-preview',
    scoped: true,
  })
  assert.deepEqual(compiled.errors, [])
  assert.ok(compiled.code.lastIndexOf('width: min(960px, 100%)') > compiled.code.lastIndexOf('width: min(520px, 100%)'))
  assert.ok(compiled.code.lastIndexOf('z-index: 1450') > compiled.code.lastIndexOf('z-index: 1400'))
  assert.ok(compiled.code.lastIndexOf('z-index: 1400') > compiled.code.lastIndexOf('z-index: 1000'))
})
