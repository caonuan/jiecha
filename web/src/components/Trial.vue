<template>
  <div class="trial">
    <section class="jc-card dialogue">
      <header class="line">
        <div class="actions">
          <span class="face"><MessageOutlined /></span>
          <div>
            <b>{{ assistantName || '接茬' }}</b>
            <small class="block">{{ room.title }} · 本群试聊</small>
          </div>
        </div>
        <a-button :disabled="busy" @click="restart"><PlusOutlined /> 新对话</a-button>
      </header>
      <div ref="scroll" class="messages" aria-live="polite">
        <div v-if="!messages.length && !pending && !busy" class="welcome">
          <div class="logo"><MessageOutlined /></div>
          <h2>想聊聊群里的什么事？</h2>
          <div class="muted">我可以翻本群的记录，接着上文聊。点回复下方能看到我参考了什么。</div>
          <button v-for="s in samples" :key="s" @click="text = s; focusInput()">
            {{ s }} <ArrowUpOutlined />
          </button>
        </div>
        <div v-for="m in messages" :key="m.id" class="turn">
          <div class="copy mine">{{ m.question }}</div>
          <div class="actions">
            <span class="face"><MessageOutlined /></span>
            <b>{{ assistantName || '接茬' }}</b>
            <small>{{ time(m.stamp).slice(5, 16) }}</small>
          </div>
          <div v-if="m.answer" class="copy">
            <template v-for="(part, i) in m.answer.split(/\*\*(.+?)\*\*/g)" :key="i">
              <strong v-if="i % 2">{{ part }}</strong>
              <template v-else>{{ part }}</template>
            </template>
          </div>
          <div v-else class="muted">
            {{ m.status === 'blocked' ? '只能讨论本群的信息。' : '这次没有生成回复，请查看调用详情。' }}
          </div>
          <button class="link" @click="emit('trace', m.id)">
            <NodeIndexOutlined /> {{ m.calls }} 次模型调用 · {{ latency(m.elapsed) }} · 查看调用
          </button>
        </div>
        <div v-if="pending" class="turn">
          <div class="copy mine">{{ pending }}</div>
          <small><LoadingOutlined /> 正在整理回答…</small>
        </div>
        <a-spin v-else-if="busy" />
      </div>
      <div class="composer">
        <textarea
          ref="input"
          v-model="text"
          rows="2"
          maxlength="1200"
          placeholder="输入问题，或接着追问…"
          aria-label="试聊提问"
          :disabled="busy"
          @keydown="onKey"
        />
        <div class="line">
          <small>Enter 提问 · Shift + Enter 换行</small>
          <a-button type="primary" :disabled="!text.trim() || busy" :loading="!!pending" @click="ask">
            <ArrowUpOutlined /> 提问
          </a-button>
        </div>
      </div>
    </section>
    <aside class="stack">
      <section v-if="last" class="jc-card box stack">
        <div class="line">
          <h2><ReadOutlined /> 参考原文</h2>
          <button class="link" @click="emit('trace', last.id)">详情</button>
        </div>
        <div v-if="references.length" class="refs">
          <button v-for="r in references" :key="r.id" class="origin" @click="emit('context', r.id)">
            <div class="line">
              <b>{{ r.sender_name || '群成员' }}</b>
              <small>{{ time(r.timestamp, false) }}</small>
            </div>
            <div class="excerpt">{{ r.content }}</div>
          </button>
        </div>
        <small v-else>本轮没有可展开的原文</small>
        <small v-if="background.length">参考画像 · {{ background.map((r) => r.nickname).join('、') }}</small>
      </section>
      <section class="jc-card box stack">
        <div class="line">
          <h2><HistoryOutlined /> 最近试聊</h2>
          <small>近 30 天</small>
        </div>
        <small v-if="!recent.length">在这里试聊后，可随时回到之前的话题。</small>
        <button
          v-for="item in recent"
          :key="item.thread"
          class="recent"
          :disabled="busy"
          :class="{ selected: item.thread === thread }"
          @click="openThread(item.thread)"
        >
          <div class="truncate1">{{ item.question }}</div>
          <small>{{ time(item.stamp).slice(5, 16) }}</small>
        </button>
      </section>
      <section class="jc-card box stack">
        <h2><DatabaseOutlined /> 群档案</h2>
        <small v-if="room.desktop_id">已合并历史归档与实时采集消息，共用本群成员画像。</small>
        <div class="line">
          <span>成员</span><b>{{ room.members }} 人</b>
        </div>
        <div class="line">
          <span>消息</span><b>{{ count(room.messages) }} 条</b>
        </div>
        <small>{{ room.first ? time(room.first, false) + ' 至 ' + time(room.last, false) : '尚无历史记录' }}</small>
      </section>
    </aside>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue';
import { message } from 'ant-design-vue';
import {
  ArrowUpOutlined,
  DatabaseOutlined,
  HistoryOutlined,
  LoadingOutlined,
  MessageOutlined,
  NodeIndexOutlined,
  PlusOutlined,
  ReadOutlined,
} from '@ant-design/icons-vue';
import { callApi, count, failure, latency, time, type Original, type Room, type Trace } from '@/api/jiecha';

const props = defineProps<{ room: Room; resume: string; assistantName: string }>();
const emit = defineEmits<{ trace: [id: string]; context: [id: number] }>();

const text = ref('');
const pending = ref('');
const busy = ref(false);
const thread = ref('');
const messages = ref<Trace[]>([]);
const recent = ref<Trace[]>([]);
const scroll = ref<HTMLElement>();
const input = ref<HTMLTextAreaElement>();

const last = computed(() => messages.value[messages.value.length - 1]);
const references = computed<Original[]>(() => {
  const steps = last.value?.steps ?? [];
  const rows = steps.filter((s) => s.event === 'search').flatMap((s) => s.data.rows ?? []);
  const byId = new Map<number, Original>();
  for (const row of rows) {
    if (Number.isInteger(row.id) && row.id > 0 && row.content) byId.set(row.id, row);
  }
  const ids: number[] = steps.find((s) => s.event === 'stop')?.data.final_ids ?? [...byId.keys()];
  return ids
    .filter((id) => byId.has(id))
    .slice(0, 12)
    .map((id) => byId.get(id)!);
});
const background = computed<{ nickname: string }[]>(
  () => last.value?.steps?.find((s) => s.event === 'profiles')?.data.rows ?? [],
);
const samples = ['群里上次是怎么定集合时间的？', '最近一周大家在聊什么？', '今天有点累，聊两句？'];

function focusInput() {
  input.value?.focus();
}

function down() {
  nextTick(() => {
    if (scroll.value) scroll.value.scrollTop = scroll.value.scrollHeight;
  });
}

function restart() {
  thread.value = Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join(
    '',
  );
  messages.value = [];
  text.value = '';
}

async function refresh() {
  const { items } = await callApi<{ items: Trace[] }>('traces', props.room.id, { kind: 'chat', page: 0 });
  recent.value = items
    .filter((r, i) => r.thread && items.findIndex((q) => q.thread === r.thread) === i)
    .slice(0, 6);
}

async function openThread(id: string) {
  busy.value = true;
  try {
    const result = await callApi<Trace[]>('history', props.room.id, { thread: id });
    if (result.length) {
      result[result.length - 1] = await callApi<Trace>('detail', props.room.id, {
        id: result[result.length - 1].id,
      });
    }
    messages.value = result;
    thread.value = id;
    text.value = '';
    down();
  } catch (e) {
    message.error(failure(e));
  } finally {
    busy.value = false;
  }
}

function onKey(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.isComposing && !event.shiftKey) {
    event.preventDefault();
    void ask();
  }
}

async function ask() {
  if (!text.value.trim() || busy.value) return;
  pending.value = text.value.trim();
  text.value = '';
  busy.value = true;
  down();
  try {
    const result = await callApi<Trace>('chat', props.room.id, {
      thread: thread.value,
      question: pending.value,
    });
    messages.value.push(result);
    refresh().catch(() => {});
  } catch (e) {
    text.value = pending.value;
    message.error(failure(e));
  } finally {
    pending.value = '';
    busy.value = false;
    down();
    nextTick(focusInput);
  }
}

onMounted(async () => {
  restart();
  if (props.resume) await openThread(props.resume);
  try {
    await refresh();
  } catch (e) {
    message.error(failure(e));
  }
});
</script>

<style scoped>
.trial {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(270px, 30%);
  gap: 16px;
  align-items: start;
}
.dialogue {
  display: flex;
  flex-direction: column;
  height: clamp(540px, calc(100dvh - 230px), 950px);
  overflow: hidden;
}
header {
  padding: 14px 20px;
  border-bottom: 1px solid var(--border-subtle);
}
.face,
.logo {
  display: grid;
  place-items: center;
  color: var(--color-accent);
  background: var(--color-accent-soft);
  border-radius: 12px;
  width: 38px;
  height: 38px;
  font-size: 20px;
}
.messages {
  min-height: 0;
  overflow: auto;
  flex: 1;
  display: flex;
  flex-direction: column;
  padding: 20px 7%;
}
.welcome {
  margin: auto;
  width: min(425px, 100%);
  display: flex;
  align-items: center;
  flex-direction: column;
  text-align: center;
  gap: 9px;
}
.logo {
  width: 58px;
  height: 58px;
  font-size: 32px;
  border-radius: 18px;
  margin-bottom: 4px;
}
.welcome h2 {
  font-size: 20px;
}
.welcome .muted {
  margin-bottom: 10px;
}
.welcome button {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  text-align: left;
  border-radius: 11px;
  border: 1px solid var(--border-strong);
  background: var(--surface-2);
  color: var(--text-secondary);
}
.welcome button:hover,
.selected {
  color: var(--color-accent);
  background: var(--color-accent-soft);
}
.turn {
  margin-bottom: 20px;
  display: grid;
  gap: 10px;
  justify-items: start;
}
.mine {
  justify-self: end;
  max-width: 88%;
  padding: 10px 15px;
  border-radius: 14px 14px 3px 14px;
  background: var(--color-accent-soft);
}
.turn .face {
  font-size: 15px;
  width: 28px;
  height: 28px;
  border-radius: 9px;
}
.composer {
  border: 1px solid var(--border-strong);
  margin: 0 20px 20px;
  border-radius: 15px;
  padding: 14px;
}
.composer:focus-within {
  border-color: var(--color-accent);
}
textarea {
  width: 100%;
  resize: none;
  background: transparent;
  border: 0;
  outline: none;
  color: var(--text-primary);
}
.recent {
  padding: 8px 10px;
  border-radius: 9px;
  text-align: left;
}
.recent:hover {
  background: var(--surface-hover);
}
.refs {
  max-height: 310px;
  overflow: auto;
}
.excerpt {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
}
@media (max-width: 980px) {
  .trial {
    grid-template-columns: minmax(0, 1fr);
  }
  .dialogue {
    height: max(570px, calc(100dvh - 235px));
  }
  .messages {
    padding: 18px 14px;
  }
  .composer {
    margin: 0 10px 10px;
  }
}
</style>
