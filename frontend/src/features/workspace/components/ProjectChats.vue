<template>
  <details
    v-if="groups.length"
    class="project-chats"
  >
    <summary>
      Project Chats <span>{{ count }}</span>
      <small>{{ summary }}</small>
    </summary>
    <div class="groups">
      <section
        v-for="group in groups"
        :key="group.project ?? ''"
      >
        <header>
          <strong>{{ group.project ?? 'Unclassified' }}</strong>
          <span>{{ group.chats.length }}</span>
          <button
            v-if="group.project"
            type="button"
            :disabled="creating"
            title="Open a blank Chat sharing reply excerpts with this project"
            @click="create(group.project)"
          >
            + New Chat
          </button>
        </header>
        <button
          v-for="chat in group.chats"
          :key="chat.id"
          class="chat"
          type="button"
          :title="chat.name"
          @click="open(chat.id)"
        >
          <span class="chat-label">
            <b>{{ chat.name }}</b>
            <small v-if="group.project && chat.project_link?.mode === 'manual' && statuses.get(chat.id)?.last_reply_excerpt">
              {{ statuses.get(chat.id)?.last_reply_excerpt }}
            </small>
          </span>
          <small v-if="chat.project_link?.mode !== 'manual'">
            {{ chat.project_link?.mode === 'managed' ? 'Managed' : 'Auto' }}
          </small>
          <span
            class="status"
            :class="{ working: statuses.get(chat.id)?.status === 'working' }"
          >
            {{ statuses.get(chat.id)?.pending_question ? 'Needs you' : statuses.get(chat.id)?.status_text || 'Open' }}
          </span>
        </button>
      </section>
      <p
        v-if="error"
        role="alert"
      >
        {{ error }}
      </p>
    </div>
  </details>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { useTerminalStore } from '@/stores/terminalStore'
import { useWorkspaceStore } from '@/stores/workspaceStore'
import { groupProjectChats } from '../presentation/projectChats'

const app = useAppStore()
const terminal = useTerminalStore()
const workspace = useWorkspaceStore()
const creating = ref(false)
const error = ref('')
const groups = computed(() => groupProjectChats(terminal.tabs, workspace.activeWorkspaceId))
const statuses = computed(() => new Map(terminal.agentStatuses.map(status => [status.tab_id, status])))
const count = computed(() => groups.value.reduce((sum, group) => sum + group.chats.length, 0))
const summary = computed(() => groups.value.map(group => group.project ?? 'Unclassified').join(' · '))

function open(id: string) {
  app.setMode('terminal')
  terminal.setActiveTab(id)
}

async function create(project: string) {
  const ws = workspace.workspaces.find(item => item.id === workspace.activeWorkspaceId)
  if (creating.value || !ws || ws.target !== 'local') return
  creating.value = true
  error.value = ''
  try {
    const tab = await terminal.createTab({
      name: `${project} · New Chat`,
      cwd: ws.path,
      session_kind: 'chat',
      target: 'local',
      chat_link: { mode: 'manual', workspace_id: ws.id, project },
    })
    if (!tab) error.value = 'Could not create the Chat. Please try again.'
    else if (app.mode === 'workspace' && ws.id === workspace.activeWorkspaceId) open(tab.id)
  } finally {
    creating.value = false
  }
}
</script>

<style scoped>
.project-chats {
  flex: none;
  font-size: 13px;
  background: var(--ch-color-surface-raised);
  border-bottom: 1px solid var(--ch-color-border-muted);
}
summary { cursor: pointer; padding: 9px 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
summary span, small, header span { color: var(--ch-color-text-muted); margin-left: 6px; }
.groups {
  display: grid;
  gap: 12px;
  padding: 2px 16px 14px;
  max-height: 36vh;
  overflow: auto;
  grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr));
  align-items: start;
}
section { min-width: 0; border: 1px solid var(--ch-color-border-muted); border-radius: 8px; }
header, .chat { display: flex; align-items: center; padding: 8px 10px; }
header { border-bottom: 1px solid var(--ch-color-border-muted); }
button { border: 0; font: inherit; color: inherit; background: transparent; cursor: pointer; }
header button, .status { margin-left: auto; font-size: 12px; white-space: nowrap; padding-left: 10px; }
header button, .working { color: var(--ch-color-accent); }
.chat { width: 100%; text-align: left; }
.chat-label { display: grid; min-width: 0; gap: 2px; }
.chat-label small { margin-left: 0; }
button:hover { background: var(--ch-color-surface-control-hover); }
strong, b, .chat-label small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
b { font-weight: 400; }
</style>
