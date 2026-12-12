<template>
  <div class="project-strip">
    <button
      v-if="link.workspace_id"
      class="workspace-name"
      type="button"
      :title="`Open ${link.workspace_name} in Agent Workspace`"
      @click="visitWorkspace"
    >
      {{ link.workspace_name }} ↗
    </button>
    <button
      type="button"
      class="project-name"
      aria-haspopup="dialog"
      aria-label="Change Chat project"
      @click="edit"
    >
      {{ link.project || (link.mode === 'off' ? 'Project off' : 'Link project') }}
      <span v-if="link.mode === 'auto' && link.workspace_id">Auto</span>
      <span v-else-if="link.mode === 'manual' && link.project">Sharing</span>
      <span aria-hidden="true">⌄</span>
    </button>
    <dialog
      ref="dialog"
      aria-label="Chat project"
      @cancel="saving && $event.preventDefault()"
      @close="request?.abort()"
    >
      <form @submit.prevent="save({ mode: 'manual', workspace_id: selected, project: project.trim() || null })">
        <strong>Chat project</strong>
        <label>
          Workspace
          <select
            v-model="selected"
            :disabled="loading || saving"
            required
            @change="project = ''"
          >
            <option
              disabled
              value=""
            >Choose a local workspace</option>
            <option
              v-for="ws in choices"
              :key="ws.workspace_id"
              :value="ws.workspace_id"
            >
              {{ ws.name }}
            </option>
          </select>
        </label>
        <label>
          Project
          <input
            v-model="project"
            :list="`projects-${link.tab_id}`"
            :disabled="!selected || saving"
            placeholder="Choose or type a name"
            maxlength="64"
            autocomplete="off"
          >
          <datalist :id="`projects-${link.tab_id}`">
            <option
              v-for="name in suggestions"
              :key="name"
              :value="name"
            />
          </datalist>
        </label>
        <p>Save a project name to share recent reply excerpts with its Chats and the maintenance Resident, even after archiving. Leave blank to group without sharing.</p>
        <p>Auto reads matching projects without sharing your replies. Unlink stops both.</p>
        <p
          v-if="error"
          role="alert"
        >
          {{ error }}
        </p>
        <div class="actions">
          <button
            type="button"
            :disabled="saving"
            @click="save({ mode: 'auto' })"
          >
            Auto
          </button>
          <button
            type="button"
            :disabled="saving"
            @click="save({ mode: 'off' })"
          >
            Unlink
          </button>
          <button
            type="button"
            :disabled="saving"
            @click="dialog?.close()"
          >
            Cancel
          </button>
          <button
            class="save"
            type="submit"
            :disabled="loading || saving || !selected"
          >
            Save
          </button>
        </div>
      </form>
    </dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import type { ChatProjectAssignment, ChatProjectLink } from '@/types'
import { useTerminalStore } from '@/stores/terminalStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'
import { useAppStore } from '@/stores/appStore'

interface Choice { workspace_id: string; name: string; projects: string[] }
const props = defineProps<{ link: ChatProjectLink }>()
const terminal = useTerminalStore()
const workspace = useWorkspaceStore()
const app = useAppStore()
const dialog = ref<HTMLDialogElement>()
const choices = ref<Choice[]>([])
const selected = ref('')
const project = ref('')
const error = ref('')
const loading = ref(false)
const saving = ref(false)
const suggestions = computed(() => choices.value.find(ws => ws.workspace_id === selected.value)?.projects ?? [])
let request: AbortController | undefined
onBeforeUnmount(() => request?.abort())

function visitWorkspace() {
  if (!props.link.workspace_id) return
  workspace.setActiveWorkspace(props.link.workspace_id)
  app.setMode('workspace')
}

async function edit() {
  request?.abort()
  const controller = new AbortController()
  request = controller
  choices.value = []
  selected.value = props.link.workspace_id ?? ''
  project.value = props.link.project ?? ''
  error.value = ''
  loading.value = true
  dialog.value?.showModal()
  try {
    const response = await fetch('/api/tabs/chat-projects', { signal: controller.signal })
    if (!response.ok) throw new Error()
    const options: Choice[] = await response.json()
    if (controller.signal.aborted) return
    choices.value = options
    if (!options.some(ws => ws.workspace_id === selected.value)) selected.value = ''
    if (!options.length) error.value = 'Create a local workspace in Agent Workspace first.'
  } catch {
    if (!controller.signal.aborted) error.value = 'Could not load projects. Reopen to retry.'
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}

async function save(preference: ChatProjectAssignment | { mode: 'off' | 'auto' }) {
  if (saving.value) return
  const id = props.link.tab_id
  saving.value = true
  error.value = ''
  try {
    const response = await fetch(`/api/tabs/${encodeURIComponent(id)}/chat-link`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(preference),
    })
    if (!response.ok) {
      error.value = response.status === 422
        ? 'Use letters, numbers, spaces, dots, +, - or _ in the project name.'
        : 'Could not save. Check the workspace and try again.'
      return
    }
    await terminal.fetchTabs({ force: true })
    dialog.value?.close()
  } catch {
    error.value = 'Could not save. Check the connection and try again.'
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
.project-strip, .actions { display: flex; align-items: center; gap: 6px; }
.project-strip {
  padding: 4px 12px;
  font-size: 12px;
  border-bottom: 1px solid var(--ch-color-border-muted);
  background: var(--ch-color-surface-raised);
}
button, select, input {
  font: inherit;
  color: var(--ch-color-text);
  background: var(--ch-color-surface-control);
  border: 1px solid var(--ch-color-border);
  border-radius: var(--ch-radius-sm);
  padding: 6px 10px;
}
button { cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
button:not(:disabled):hover { background: var(--ch-color-surface-control-hover); }
.project-strip > button {
  text-overflow: ellipsis;
  overflow: hidden;
  white-space: nowrap;
  background: transparent;
  border-color: transparent;
  padding: 3px 6px;
}
.workspace-name, .save { color: var(--ch-color-accent); }
.project-name span, p { color: var(--ch-color-text-muted); }
dialog {
  margin: auto;
  width: min(390px, 92vw);
  padding: 20px;
  box-sizing: border-box;
  border-radius: 12px;
  border: 1px solid var(--ch-color-border);
  background: var(--ch-color-surface-raised);
  color: var(--ch-color-text);
  font-size: 13px;
}
dialog::backdrop { background: rgb(0 0 0 / 40%); }
form, label { display: grid; gap: 14px; min-width: 0; }
label { gap: 5px; }
select, input { min-width: 0; }
strong { font-size: 16px; }
p { margin: 0; line-height: 1.5; }
p[role=alert] { color: var(--ch-color-danger); }
.actions { flex-wrap: wrap; }
.actions button:nth-child(3) { margin-left: auto; }
</style>
