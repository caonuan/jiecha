<template>
  <div class="jc-card box stack">
    <div class="line filters">
      <div class="actions">
        <h2>
          调用记录 <small>{{ count(total) }} 次请求</small>
        </h2>
        <button class="sent-filter" :aria-pressed="kind === 'sent'" @click="toggleSent">
          已自动发送 {{ count(sent) }} 条
        </button>
      </div>
      <div class="actions selectors">
        <a-select
          v-model:value="group"
          aria-label="跟踪群聊"
          class="room-filter"
          show-search
          option-filter-prop="label"
          :options="groups"
          @change="filter"
        />
        <a-select
          v-model:value="kind"
          aria-label="调用类型"
          class="kind-filter"
          :options="types"
          @change="filter"
        />
        <a-button aria-label="刷新调用" :loading="busy" @click="load()"><ReloadOutlined /></a-button>
      </div>
    </div>
    <small>最近 30 天 · 第一页每 10 秒自动刷新。点开任意一条可查看模型调用、检索依据与合规检查过程。</small>
    <div class="table">
      <div class="item head">
        <span>时间</span>
        <span>来源</span>
        <span>群聊 / 请求 / 实际回复</span>
        <span>调用</span>
        <span>输入 / 输出 tokens</span>
        <span>耗时</span>
        <span>状态</span>
      </div>
      <button v-for="r in rows" :key="r.id" class="item" @click="$emit('trace', r.id, r.group_id)">
        <small>{{ time(r.stamp).slice(5) }}</small>
        <span class="kind">{{ kinds[r.kind] }}</span>
        <div class="summary">
          <small class="truncate1">
            {{ title(r) }}
            <template v-if="r.kind === 'desktop'"> · {{ r.sender || '发送人未知' }} {{ r.trigger }}</template>
          </small>
          <div class="truncate1" :title="r.question">{{ r.question }}</div>
          <div v-if="r.sent_text" class="truncate1 reply">{{ r.sent_text }}</div>
        </div>
        <span class="n">{{ r.calls }} 次</span>
        <span class="tokens">{{ count(r.input_tokens) }} / {{ count(r.output_tokens) }}</span>
        <span class="duration">{{ latency(r.elapsed) }}</span>
        <span v-if="r.status === 'blocked'" class="tag failed">安全拦截</span>
        <span
          v-else-if="r.kind === 'desktop' && (r.delivery || r.status === 'ok')"
          class="tag"
          :class="{
            ok: r.delivery === 'sent' || r.late_echo,
            failed: !r.late_echo && ['failed', 'blocked', 'unknown', 'expired'].includes(r.delivery || ''),
          }"
        >
          {{ deliveryLabel(r) }}
        </span>
        <span v-else class="tag" :class="r.status">{{ statuses[r.status] }}</span>
      </button>
      <div v-if="!rows.length" class="empty">{{ busy ? '正在读取…' : '还没有这类调用记录' }}</div>
    </div>
    <a-pagination
      v-if="total > 20"
      v-model:current="page"
      :total="total"
      :page-size="20"
      :show-size-changer="false"
      size="small"
      @change="load()"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { message } from 'ant-design-vue';
import { ReloadOutlined } from '@ant-design/icons-vue';
import {
  callApi,
  count,
  deliveryLabel,
  failure,
  kinds,
  latency,
  statuses,
  time,
  type Trace,
} from '@/api/jiecha';

const props = defineProps<{ options: { value: string; label: string }[] }>();
defineEmits<{ trace: [id: string, group: string] }>();

const groups = computed(() => [{ value: '*', label: '全部群聊' }, ...props.options]);
const types = [
  { value: '', label: '全部类型' },
  { value: 'sent', label: '已自动发送' },
  { value: 'security', label: '安全审计' },
  ...Object.entries(kinds).map(([value, label]) => ({ value, label })),
];

const page = ref(1);
const total = ref(0);
const sent = ref(0);
const kind = ref('');
const group = ref('*');
const rows = ref<Trace[]>([]);
const busy = ref(false);
let generation = 0;
let timer = 0;

const title = (r: Trace) => props.options.find((g) => g.value === r.group_id)?.label || r.group_title || r.group_id;

async function load(quiet = false) {
  const token = ++generation;
  if (!quiet) busy.value = true;
  try {
    const result = await callApi<{ items: Trace[]; total: number; sent: number }>('traces', group.value, {
      kind: kind.value,
      page: page.value - 1,
    });
    if (token === generation) {
      rows.value = result.items;
      total.value = result.total;
      sent.value = result.sent;
    }
  } catch (e) {
    if (!quiet && token === generation) message.error(failure(e));
  } finally {
    if (token === generation) busy.value = false;
  }
}

function filter() {
  page.value = 1;
  rows.value = [];
  total.value = 0;
  sent.value = 0;
  void load();
}

function toggleSent() {
  kind.value = kind.value === 'sent' ? '' : 'sent';
  filter();
}

onMounted(() => {
  void load();
  timer = window.setInterval(() => {
    if (document.visibilityState === 'visible' && page.value === 1 && !busy.value) void load(true);
  }, 10000);
});

onUnmounted(() => {
  window.clearInterval(timer);
  generation++;
});
</script>

<style scoped>
.sent-filter {
  color: var(--color-accent);
  background: var(--color-accent-soft);
  padding: 5px 10px;
  border-radius: 8px;
  font-size: 13px;
}
.sent-filter[aria-pressed='true'] {
  box-shadow: inset 0 0 0 1px currentColor;
}
.room-filter {
  width: 190px;
}
.kind-filter {
  width: 135px;
}
.item {
  display: grid;
  grid-template-columns: 117px 72px minmax(110px, 1fr) 50px 135px 64px 80px;
  align-items: center;
  gap: 10px;
  text-align: left;
  padding: 13px 12px;
  width: 100%;
  font-size: 13px;
  border-bottom: 1px solid var(--border-subtle);
  font-variant-numeric: tabular-nums;
}
.head {
  background: var(--surface-2);
  color: var(--text-secondary);
}
button.item:hover {
  background: var(--surface-hover);
}
.summary {
  display: grid;
  min-width: 0;
  gap: 4px;
}
.reply {
  color: var(--text-secondary);
  border-left: 2px solid var(--color-accent);
  padding-left: 8px;
}
.kind {
  color: var(--color-accent);
}
@media (max-width: 1160px) {
  .item {
    grid-template-columns: 1fr 65px 80px;
    padding: 12px 0;
    gap: 7px;
  }
  .summary {
    grid-column: 1 / -1;
    grid-row: 1;
    font-size: 15px;
  }
  .item.head,
  .tokens,
  .n,
  .duration {
    display: none;
  }
  .tag {
    justify-self: end;
  }
}
@media (max-width: 600px) {
  .selectors {
    width: 100%;
  }
  .room-filter {
    flex: 1;
    min-width: 0;
  }
  .kind-filter {
    width: 118px;
  }
}
</style>
