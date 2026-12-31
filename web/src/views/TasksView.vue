<template>
  <PageContainer title="任务队列">
    <template #titleExtra>
      <small><LockOutlined /> 外部执行器可选扩展</small>
    </template>
    <template #extra>
      <a-button v-if="!disabled" aria-label="刷新任务" :loading="loading" @click="load"><ReloadOutlined /></a-button>
    </template>

    <div v-if="disabled" class="jc-card disabled-box">
      <h3>外部任务队列当前未启用</h3>
      <p>
        本仓库默认关闭外部任务队列（<code>JIECHA_ENABLE_TASKS=0</code>），不会在群聊中登记任务，也不包含第三方云端执行器。如果你已自行接入外部任务执行器并希望使用本机审批队列，可使用下方命令启动工作台：
      </p>
      <pre>JIECHA_ENABLE_TASKS=1 python3 -m jiecha web</pre>
    </div>

    <div v-else class="workspace">
      <div>
        <section ref="form" class="jc-card">
          <div class="line">
            <h3>{{ parent ? '接着修改' : '新建任务' }}</h3>
            <a-button v-if="parent || source" type="link" @click="reset">重新开始</a-button>
          </div>
          <a-segmented v-if="options.length > 1" v-model:value="kind" :options="options" />
          <template v-if="source">
            <OriginalMedia :key="source.message" :id="source.message" :group="source.group" image />
            <p>提交即确认有权使用该原图；任务批准后将进入本机排队，交由你配置的外部执行器处理。</p>
          </template>
          <template v-if="parent">
            <p>沿用该版本之前的任务上下文，后续修图会附上最近一张成品图。</p>
            <button class="reference" @click="history(parent)">{{ parent.prompt }}</button>
          </template>
          <a-textarea
            v-if="!localVideo"
            v-model:value="prompt"
            :auto-size="{ minRows: 4, maxRows: 14 }"
            :placeholder="hint"
            aria-label="任务要求"
          />
          <p>
            {{
              localVideo
                ? '使用选定图片在本地生成短片任务，不自动上传外部服务。'
                : kind === 'video'
                  ? '进入外部执行队列，先生成首帧图再合成短片。'
                  : '简单任务提交后直接进入排队队列；复杂、批量或群内委托任务需你在此人工批准后才会入队。'
            }}
          </p>
          <p v-if="parent">在这里继续修改的版本仅保留在本机任务列表，不会自动发回群里。</p>
          <a-button
            block
            type="primary"
            :disabled="!enabled(kind) || (!localVideo && !prompt.trim())"
            :loading="busy"
            @click="submit"
          >
            提交任务
          </a-button>
        </section>
        <p class="side-tip">
          开启 <code>JIECHA_ENABLE_TASKS=1</code> 后，群内符合规则的任务委托会进入「待审批」列表，须本人人工核对并批准后才会流转给外部执行器。
        </p>
      </div>

      <div>
        <div class="line">
          <a-segmented
            v-model:value="filter"
            :options="[
              { value: 'all', label: '全部任务' },
              { value: 'pending', label: '待审批 · ' + pending },
            ]"
            @change="page = 1; load()"
          />
          <small>共 {{ total }} 条</small>
        </div>
        <a-alert v-if="error" type="error" :message="error" style="margin-top: 12px" />
        <a-empty
          v-if="!items.length && !loading"
          :description="filter === 'pending' ? '暂无待审批任务' : '暂无任务记录'"
        />
        <section v-for="item in items" :key="item.id" class="jc-card">
          <div class="line">
            <strong>
              {{ labels[item.kind] }} <small>{{ time(item.created) }}</small>
            </strong>
            <a-tag :color="colors[item.state]">{{ states[item.state] }}</a-tag>
          </div>
          <p v-if="item.room">来自 {{ item.room }} · {{ item.sender?.replace(/^display:/, '') }}</p>
          <div class="txt">{{ item.prompt }}</div>
          <template v-if="item.delivery">
            <p v-if="item.delivery !== 'waiting' || item.state === 'done' || item.state === 'failed'">
              {{ deliveries[item.delivery] }}
            </p>
            <p v-else-if="item.state !== 'rejected'">引用修图 · 完成后交由外部传输回传「{{ item.room }}」</p>
            <details :open="item.state === 'pending'">
              <summary>查看引用的原图</summary>
              <OriginalMedia group="" :id="item.id" image source />
            </details>
          </template>
          <p v-if="item.state === 'pending' && !enabled(item.kind)">视频任务当前已暂停，不能批准执行。</p>
          <p v-else-if="item.state === 'pending'">
            {{ item.reason }} ·
            {{
              item.kind === 'video' && item.local_video
                ? '仅本地处理'
                : '批准后将进入排队队列交由外部执行器处理，请确认内容与素材合规。'
            }}
          </p>
          <p v-if="item.approved">已批准 · {{ time(item.approved) }}</p>
          <div v-if="item.answer" class="txt answer">{{ item.answer }}</div>
          <OriginalMedia v-if="item.asset" group="" :id="item.id" :size="item.size" :image="item.asset === 'image'" />
          <div class="actions">
            <a-button v-if="item.parent || item.source_group" size="small" @click="history(item)">查看上下文</a-button>
            <a-button v-if="item.state === 'done' && enabled(item.kind)" size="small" @click="follow(item)">
              继续修改
            </a-button>
            <a-button
              v-if="item.state === 'done' && item.asset === 'image' && item.delivery === 'blocked'"
              size="small"
              type="primary"
              :disabled="busy"
              @click="redeliver(item)"
            >
              加入补发队列
            </a-button>
            <template v-if="item.state === 'pending'">
              <a-button size="small" :disabled="busy" @click="decide(item, false)">拒绝</a-button>
              <a-button
                v-if="enabled(item.kind)"
                size="small"
                type="primary"
                :disabled="busy"
                @click="decide(item, true)"
              >
                {{ item.delivery ? '批准并回传' : '批准执行' }}
              </a-button>
            </template>
          </div>
        </section>
        <a-pagination
          v-if="total > 20"
          v-model:current="page"
          :total="total"
          :page-size="20"
          :show-size-changer="false"
          @change="load"
        />
      </div>
    </div>

    <a-drawer :open="!!versions.length" title="任务上下文" width="min(480px,100vw)" @close="versions = []">
      <section v-for="(r, i) in versions" :key="r.id" class="jc-card">
        <small>版本 {{ i + 1 }} · {{ time(r.created) }}</small>
        <OriginalMedia v-if="r.source_group && r.source_id" :group="r.source_group" :id="r.source_id" image />
        <div class="txt">{{ r.prompt }}</div>
        <div v-if="r.answer" class="txt answer">{{ r.answer }}</div>
        <OriginalMedia v-if="r.asset" group="" :id="r.id" :size="r.size" :image="r.asset === 'image'" />
        <a-button v-if="r.state === 'done' && enabled(r.kind)" size="small" @click="follow(r)">从这里继续</a-button>
      </section>
    </a-drawer>
  </PageContainer>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { message } from 'ant-design-vue';
import { LockOutlined, ReloadOutlined } from '@ant-design/icons-vue';
import PageContainer from '@/components/PageContainer.vue';
import OriginalMedia from '@/components/OriginalMedia.vue';
import { ApiError, callApi, failure, time } from '@/api/jiecha';

const labels = { text: '文字', image: '生图 / 修图', video: '图片转短片' } as const;
const states = {
  pending: '待审批',
  queued: '排队中',
  running: '执行中',
  failed: '未完成',
  done: '已完成',
  rejected: '已拒绝',
} as const;
const colors = {
  pending: 'orange',
  queued: 'default',
  running: 'blue',
  failed: 'red',
  done: 'green',
  rejected: 'default',
} as const;
const deliveries = {
  waiting: '等待回传',
  redeliver: '已加入补发队列，等待外部传输回传',
  sent: '已在原群确认回显',
  blocked: '未回传，请核对原消息和群绑定',
  unknown: '回传状态未确认，不会自动重发',
  notified: '已在原群提示执行失败',
} as const;

type Kind = keyof typeof labels;
type Job = {
  id: string;
  parent?: string;
  kind: Kind;
  prompt: string;
  state: keyof typeof states;
  created: number;
  approved?: number;
  answer?: string;
  asset?: string;
  size?: number;
  room?: string;
  sender?: string;
  reason?: string;
  source_group?: string;
  source_id?: number;
  local_video: boolean;
  delivery?: keyof typeof deliveries;
};
type Results = { items: Job[]; total: number; pending: number; video_enabled: boolean };

const route = useRoute();
const router = useRouter();
const source = ref<{ group: string; message: number }>();
if (typeof route.query.group === 'string' && Number.isSafeInteger(Number(route.query.message))) {
  source.value = { group: route.query.group, message: Number(route.query.message) };
}

const form = ref<HTMLElement>();
const kind = ref<Kind>('image');
const prompt = ref('');
const parent = ref<Job>();
const videoEnabled = ref(false);
const disabled = ref(false);
const enabled = (k: string) => k !== 'video' || videoEnabled.value;
const hasImage = ref(false);
const localVideo = computed(() => kind.value === 'video' && Boolean(source.value || hasImage.value));
const options = computed(() =>
  Object.entries(labels)
    .filter(([k]) => enabled(k) && (!source.value || k !== 'text'))
    .map(([value, label]) => ({ value, label })),
);
const hint = computed(() =>
  kind.value === 'text'
    ? '写一段周末活动邀请，语气轻松一点'
    : kind.value === 'image' && (source.value || hasImage.value)
      ? '把背景改成深蓝色，其他不变'
      : '描述想要的画面、构图和风格',
);

const items = ref<Job[]>([]);
const versions = ref<Job[]>([]);
const page = ref(1);
const total = ref(0);
const pending = ref(0);
const filter = ref('all');
const loading = ref(false);
const busy = ref(false);
const error = ref('');
let seq = 0;
let timer = 0;

async function load() {
  const n = ++seq;
  loading.value = true;
  try {
    const res = await callApi<Results>('tasks', undefined, {
      page: page.value - 1,
      pending: filter.value === 'pending',
    });
    if (n !== seq) return;
    disabled.value = false;
    videoEnabled.value = res.video_enabled === true;
    if (!enabled(kind.value)) kind.value = 'image';
    items.value = res.items;
    total.value = res.total;
    pending.value = res.pending;
    error.value = '';
    if (!items.value.length && page.value > 1) {
      page.value = 1;
      void load();
    }
  } catch (e) {
    if (n !== seq) return;
    if (e instanceof ApiError && e.status === 403) {
      disabled.value = true;
      error.value = '';
    } else {
      error.value = failure(e);
    }
  } finally {
    if (n === seq) loading.value = false;
  }
}

function reset() {
  prompt.value = '';
  parent.value = undefined;
  hasImage.value = false;
  versions.value = [];
  source.value = undefined;
  if (route.query.group) void router.replace({ path: '/tasks' });
}

async function history(r: Job) {
  try {
    versions.value = await callApi<Job[]>('task_history', undefined, { id: r.id });
  } catch (e) {
    message.error(failure(e));
  }
}

async function follow(r: Job) {
  try {
    const path = await callApi<Job[]>('task_history', undefined, { id: r.id });
    reset();
    parent.value = r;
    hasImage.value = path.some((j) => j.asset === 'image');
    kind.value = r.kind === 'video' ? 'image' : r.kind;
    form.value?.scrollIntoView({ block: 'start' });
  } catch (e) {
    message.error(failure(e));
  }
}

async function submit() {
  if (busy.value || !enabled(kind.value)) return;
  busy.value = true;
  try {
    const row = await callApi<Job>('task_create', undefined, {
      kind: kind.value,
      prompt: localVideo.value ? '将选定图片合成短片' : prompt.value,
      parent: parent.value?.id ?? null,
      group: source.value?.group ?? null,
      message: source.value?.message ?? null,
    });
    reset();
    filter.value = 'all';
    page.value = 1;
    message.success(states[row.state]);
    await load();
  } catch (e) {
    message.error(failure(e));
  } finally {
    busy.value = false;
  }
}

async function decide(r: Job, accept: boolean) {
  if (busy.value || (accept && !enabled(r.kind))) return;
  busy.value = true;
  try {
    await callApi(accept ? 'task_approve' : 'task_reject', undefined, { id: r.id });
  } catch (e) {
    message.error(failure(e));
  } finally {
    busy.value = false;
    await load();
  }
}

async function redeliver(r: Job) {
  if (busy.value) return;
  busy.value = true;
  try {
    await callApi('task_redeliver', undefined, { id: r.id });
    message.success('已加入补发队列');
  } catch (e) {
    message.error(failure(e));
  } finally {
    busy.value = false;
    await load();
  }
}

onMounted(() => {
  void load();
  timer = window.setInterval(() => {
    if (!document.hidden && !disabled.value && !loading.value && !busy.value) void load();
  }, 6000);
});

onBeforeUnmount(() => window.clearInterval(timer));
</script>

<style scoped>
.disabled-box {
  padding: 24px;
  max-width: 720px;
}
.disabled-box pre {
  background: var(--surface-2);
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 12px 14px;
  margin: 12px 0 0;
  font-size: 13px;
  overflow-x: auto;
}
.workspace {
  display: grid;
  grid-template-columns: minmax(300px, 2fr) minmax(0, 3fr);
  gap: 24px;
  max-width: 1160px;
  margin: auto;
}
.workspace > div {
  min-width: 0;
}
section {
  padding: 18px;
  margin: 14px 0;
  overflow-wrap: anywhere;
}
section:first-child {
  margin-top: 0;
}
.line,
.actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.line {
  justify-content: space-between;
}
.actions {
  justify-content: flex-end;
}
.actions:not(:empty) {
  margin-top: 12px;
}
h3 {
  margin: 0;
  font-size: 16px;
}
small,
p {
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 400;
  line-height: 1.65;
}
p {
  margin: 12px 0;
}
.txt,
.reference {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  line-height: 1.7;
  margin-top: 10px;
}
.reference {
  text-align: left;
  color: var(--color-accent);
  max-height: 120px;
  overflow: auto;
  width: 100%;
}
.answer {
  background: var(--surface-subtle);
  padding: 10px;
  border-radius: 8px;
  max-height: 420px;
  overflow: auto;
}
textarea {
  margin-top: 14px;
}
@media (max-width: 850px) {
  .workspace {
    display: block;
  }
  .workspace > div + div {
    margin-top: 20px;
  }
  section {
    padding: 12px;
  }
}
</style>
