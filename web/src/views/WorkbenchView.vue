<template>
  <PageContainer title="群聊工作台">
    <template #extra>
      <a-select
        v-if="room && tab !== 'owner' && tab !== 'calls' && tab !== 'eval'"
        :value="room.id"
        class="group-picker"
        aria-label="当前群聊"
        show-search
        option-filter-prop="label"
        :options="options"
        @change="changeGroup"
      >
        <template #suffixIcon><TeamOutlined /></template>
      </a-select>
      <a-button
        v-if="tab !== 'calls' && tab !== 'eval'"
        :aria-label="tab === 'owner' ? '刷新本人画像' : '刷新当前群'"
        :loading="loading"
        @click="load"
      >
        <ReloadOutlined />
      </a-button>
    </template>

    <a-alert v-if="error" type="error" show-icon :message="error" />

    <div class="wx">
      <div class="tabs">
        <nav>
          <button v-for="item in tabs" :key="item.id" :class="{ current: tab === item.id }" @click="choose(item.id)">
            <component :is="item.icon" />{{ item.name }}
            <span v-if="item.id === 'people' && room">{{ room.members }}</span>
          </button>
        </nav>
        <small v-if="tab === 'owner'">跨群汇总与助手口吻 · 仅保存在本机</small>
        <small v-else-if="tab === 'calls'">仅本地查看 · 浏览调用不会发送消息</small>
        <small v-else-if="tab === 'eval'">体验体检、双盲投票与回归题库 · 仅本机运行</small>
        <small v-else-if="room">{{ count(room.messages) }} 条本群记录 · 仅本机试聊，不对外发送</small>
      </div>

      <Owner v-if="tab === 'owner'" :key="'owner/' + version" @dirty="dirty = $event" />
      <EvalDashboard v-else-if="tab === 'eval'" :key="'eval/' + version" :assistant-name="assistantName" />
      <component
        :is="activeTabView"
        v-else-if="room && activeTabView"
        ref="panel"
        :key="room.id + '/' + tab + '/' + version"
        v-bind="tab === 'chat' ? { assistantName } : tab === 'calls' ? { options } : {}"
        :room="room"
        :resume="resume"
        @trace="showTrace"
        @context="showContext"
        @resume="resumeChat"
        @dirty="dirty = $event"
      />
      <a-spin v-else-if="loading" />
      <div v-else-if="!error" class="jc-card p-8 stack">
        <h2>还没有可用的群聊记录</h2>
        <div class="muted">
          请先在命令行导入 ChatLab 格式群聊导出，再点击右上角刷新按钮。也可以先切换到「本人画像与口吻」或「效果体检」查看。
        </div>
        <pre class="hint-cmd">python3 -m jiecha import examples/chatlab</pre>
      </div>

      <TraceDrawer
        v-if="traceId && (traceGroup || room)"
        :key="traceId"
        :group="traceGroup || room!.id"
        :id="traceId"
        @close="traceId = ''"
        @context="showContext"
        @resume="resumeChat"
      />

      <a-drawer :open="!!rowId" title="原始对话" :width="'min(530px, 100vw)'" @close="rowId = 0">
        <div class="wx">
          <p class="muted">{{ rooms.find((g) => g.id === (traceGroup || room?.id))?.title }} · 相邻的本群消息</p>
          <a-spin v-if="contextLoading" />
          <div v-for="r in rows" :key="r.id" class="origin" :class="{ target: r.id === rowId }">
            <div class="line">
              <b>{{ r.sender_name || '群成员' }}</b>
              <small>{{ time(r.timestamp) }}</small>
            </div>
            <div class="copy">{{ r.content || '（非文字消息）' }}</div>
          </div>
        </div>
      </a-drawer>
    </div>
  </PageContainer>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { onBeforeRouteLeave, useRoute } from 'vue-router';
import { message } from 'ant-design-vue';
import {
  CommentOutlined,
  ExperimentOutlined,
  NodeIndexOutlined,
  ReloadOutlined,
  SearchOutlined,
  TeamOutlined,
  UserOutlined,
} from '@ant-design/icons-vue';
import PageContainer from '@/components/PageContainer.vue';
import Owner from '@/components/Owner.vue';
import EvalDashboard from '@/components/EvalDashboard.vue';
import Trial from '@/components/Trial.vue';
import Calls from '@/components/Calls.vue';
import People from '@/components/People.vue';
import Search from '@/components/Search.vue';
import TraceDrawer from '@/components/TraceDrawer.vue';
import { callApi, count, failure, time, type Original, type Room } from '@/api/jiecha';

const tabs = [
  { id: 'chat', name: '试聊', icon: CommentOutlined, view: Trial },
  { id: 'calls', name: 'AI 调用跟踪', icon: NodeIndexOutlined, view: Calls },
  { id: 'people', name: '成员画像', icon: TeamOutlined, view: People },
  { id: 'search', name: '群记录', icon: SearchOutlined, view: Search },
  { id: 'owner', name: '本人画像与口吻', icon: UserOutlined, view: Owner },
  { id: 'eval', name: '效果体检', icon: ExperimentOutlined, view: EvalDashboard },
];

const assistantName = ref('接茬');
const room = ref<Room>();
const rooms = ref<Room[]>([]);
const options = computed(() =>
  rooms.value.map((g) => ({
    value: g.id,
    label:
      g.title +
      (rooms.value.filter((i) => i.title === g.title).length > 1
        ? (g.id.startsWith('local-') ? ' · 实时 ' : ' · 存档 ') + g.id.slice(-6)
        : ''),
  })),
);

const initial = useRoute().query.tab;
const validTabs = new Set(tabs.map((t) => t.id));
const tab = ref(typeof initial === 'string' && validTabs.has(initial) ? initial : 'chat');
const activeTabView = computed(() => tabs.find((t) => t.id === tab.value)?.view);

const loading = ref(false);
const error = ref('');
const version = ref(0);
const traceGroup = ref('');
const dirty = ref(false);
const traceId = ref('');
const resume = ref('');
const rows = ref<Original[]>([]);
const rowId = ref(0);
const contextLoading = ref(false);
const panel = ref<{ flushIdentity?: () => Promise<boolean> }>();

async function canLeave() {
  if (panel.value?.flushIdentity && !(await panel.value.flushIdentity())) return false;
  return !dirty.value || window.confirm('离开会放弃未保存的画像修改，确定继续吗？');
}

onBeforeRouteLeave(() => canLeave());

function reset() {
  dirty.value = false;
  traceGroup.value = '';
  traceId.value = '';
  resume.value = '';
  rowId.value = 0;
  rows.value = [];
  version.value++;
}

async function changeGroup(id: string) {
  if (await canLeave()) selectGroup(id);
}

function selectGroup(id: string): boolean {
  const target = rooms.value.find((g) => g.id === id || g.desktop_id === id);
  if (!target) {
    message.error('当前群不在可用列表中，请刷新后重试');
    return false;
  }
  reset();
  room.value = target;
  sessionStorage.setItem('jiecha-group', target.id);
  return true;
}

async function choose(id: string) {
  if (id !== tab.value && (await canLeave())) {
    reset();
    tab.value = id;
    if (!room.value && id !== 'owner' && id !== 'eval') void load();
  }
}

function showTrace(id: string, group?: string) {
  traceGroup.value = group || '';
  traceId.value = id;
}

async function resumeChat(thread: string) {
  if (!(await canLeave())) return;
  if (traceGroup.value && traceGroup.value !== room.value?.id) {
    if (!selectGroup(traceGroup.value)) return;
  } else {
    reset();
  }
  tab.value = 'chat';
  resume.value = thread;
}

async function showContext(id: number) {
  if (!room.value && !traceGroup.value) return;
  const g = traceGroup.value || room.value!.id;
  rowId.value = id;
  rows.value = [];
  contextLoading.value = true;
  try {
    const values = await callApi<Original[]>('context', g, { id });
    if (g === (traceGroup.value || room.value?.id) && id === rowId.value) rows.value = values;
  } catch (e) {
    message.error(failure(e));
  } finally {
    if (id === rowId.value) contextLoading.value = false;
  }
}

async function load() {
  if (!(await canLeave())) return;
  loading.value = true;
  error.value = '';
  reset();
  const id = room.value?.id ?? sessionStorage.getItem('jiecha-group');
  room.value = undefined;
  try {
    const state = await callApi<{ groups: Room[]; assistant_name: string }>('state');
    rooms.value = state.groups;
    assistantName.value = state.assistant_name || '接茬';
    room.value = rooms.value.find((g) => g.id === id || g.desktop_id === id) ?? rooms.value[0];
    if (room.value && room.value.desktop_id === id) sessionStorage.setItem('jiecha-group', room.value.id);
  } catch (e) {
    error.value = failure(e);
  } finally {
    loading.value = false;
  }
}

onMounted(() => void load());
</script>

<style>
.group-picker {
  width: min(300px, 64vw);
}
.wx {
  color: var(--text-primary);
  font-size: 14px;
  min-width: 0;
}
.wx .tabs,
.wx .line,
.wx .actions,
.wx .tabs nav,
.wx h2,
.wx .tag,
.wx .tabs button {
  display: flex;
  align-items: center;
  gap: 9px;
}
.wx .line,
.wx .tabs {
  justify-content: space-between;
  flex-wrap: wrap;
}
.wx .tabs {
  border-bottom: 1px solid var(--border-strong);
  margin-bottom: 16px;
}
.wx .tabs nav {
  gap: 24px;
}
.wx .tabs button {
  padding: 6px 0 13px;
  border: 0;
  color: var(--text-secondary);
  border-bottom: 2px solid transparent;
  font-weight: 500;
  gap: 7px;
}
.wx .tabs button.current {
  color: var(--color-accent);
  border-color: currentColor;
  font-weight: 600;
}
.wx .tabs button span:not(.anticon) {
  border-radius: 10px;
  padding: 1px 7px;
  font-size: 11px;
  background: var(--surface-subtle);
}
.wx h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}
.wx small,
.wx .muted {
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
}
.wx .box {
  padding: 20px;
  min-width: 0;
}
.wx.stack,
.wx .stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}
.wx .link {
  color: var(--color-accent);
  font-size: 13px;
  cursor: pointer;
}
.wx .link:hover {
  text-decoration: underline;
}
.wx .tag {
  background: var(--surface-subtle);
  color: var(--text-secondary);
  padding: 3px 9px;
  border-radius: 16px;
  font-size: 12px;
  width: fit-content;
  display: inline-flex;
  gap: 4px;
}
.wx .ok {
  background: rgba(16, 185, 129, 0.12);
  color: var(--color-success);
}
.wx .failed,
.wx .interrupted,
.wx .blocked {
  color: var(--color-down);
}
.wx .copy {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  line-height: 1.75;
}
.wx .origin {
  border-bottom: 1px solid var(--border-subtle);
  padding: 12px;
  text-align: left;
  width: 100%;
}
.wx .target {
  border-radius: 10px;
  background: var(--color-accent-soft);
}
.wx button.origin:hover {
  background: var(--surface-hover);
}
.wx .empty {
  text-align: center;
  color: var(--text-secondary);
  padding: 40px 12px;
}
.wx .actions {
  flex-wrap: wrap;
}
.wx .truncate1 {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  min-width: 0;
}
.hint-cmd {
  margin: 0;
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--surface-2);
  border: 1px solid var(--border-subtle);
  font-size: 13px;
  overflow-x: auto;
}
@media (max-width: 850px) {
  .wx .tabs nav {
    gap: 16px;
    width: 100%;
    overflow: auto;
    white-space: nowrap;
  }
  .wx .tabs button {
    flex: none;
    gap: 4px;
    font-size: 13px;
  }
  .wx .tabs > small {
    display: none;
  }
  .wx .box {
    padding: 14px;
  }
}
@media (max-width: 530px) {
  .wx .tabs nav {
    gap: 8px;
    justify-content: space-between;
  }
  .wx .tabs button {
    font-size: 13px;
  }
  .wx .tabs button span:not(.anticon) {
    display: none;
  }
  .wx .tabs button .anticon {
    display: none;
  }
}
</style>
