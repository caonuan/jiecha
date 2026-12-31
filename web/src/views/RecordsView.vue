<template>
  <PageContainer title="聊天记录">
    <template #titleExtra>
      <span class="visibility"><LockOutlined /> 仅本机浏览</span>
    </template>
    <template #extra>
      <a-segmented v-model:value="source" :options="sources" @change="switchSource" />
      <a-button aria-label="刷新记录" :loading="busy" @click="load()"><ReloadOutlined /></a-button>
    </template>

    <section class="jc-card archive">
      <aside>
        <div class="rail-heading">
          群聊 <span>{{ groups.length }}</span>
        </div>
        <button
          v-for="g in options"
          :key="g.value"
          :class="{ selected: g.value === group }"
          :title="g.label"
          @click="choose(g.value)"
        >
          <TeamOutlined /><span>{{ g.label }}</span><b>{{ count(g.total) }}</b>
        </button>
      </aside>

      <main>
        <div class="filters">
          <a-select
            class="mobile-groups"
            aria-label="选择群聊"
            :value="group"
            :options="options"
            show-search
            option-filter-prop="label"
            @change="choose"
          />
          <a-input-search
            v-model:value="draft"
            allow-clear
            :maxlength="240"
            class="query"
            placeholder="搜发言人、原文或识别结果"
            @search="search"
          />
          <a-range-picker
            v-model:value="dates"
            value-format="YYYY-MM-DD"
            :placeholder="['开始日期', '结束日期']"
            @change="load()"
          />
          <button v-if="term || dates?.length" class="clear" @click="clear">清除筛选</button>
        </div>

        <div class="types">
          <button
            v-for="k in kinds"
            :key="k.value"
            :class="{ active: kind === k.value }"
            @click="kind = k.value; load()"
          >
            <component :is="k.icon" />{{ k.label }}<span>{{ count(total(k.value)) }}</span>
          </button>
        </div>

        <div class="summary">
          <span v-if="term" class="keyword">“{{ term }}”</span>
          <span v-if="range">{{ range }}</span>
          <span v-if="source === 'desktop'">仅统计已归档的实时采集消息，含助手回复</span>
          <span v-if="source === 'desktop' && group !== '*' && visible[0]?.checked">
            上次采样 {{ time(visible[0].checked) }}
          </span>
          <span v-if="source === 'desktop' && gaps" class="gap-note">
            历史采样累计 {{ gaps }} 次未接上前文，可能有遗漏
          </span>
          <span v-if="source === 'all'">归档导入与实时采集已对账的消息只计一次</span>
          <span v-if="kind === 'image' || kind === 'video'">图片可点开，视频按需加载，缺原件时仅显示归档记录</span>
        </div>

        <div ref="list" class="timeline" :aria-busy="busy">
          <a-alert v-if="error" type="error" show-icon :message="error" />
          <div v-else-if="busy" class="empty"><a-spin /></div>
          <a-empty v-else-if="!rows.length" class="empty" description="没有符合条件的群消息" />
          <article v-for="r in rows" :key="r.id">
            <div class="avatar" :class="{ bot: r.assistant, media: isMedia(r) }">
              <PictureOutlined v-if="r.type === 1" />
              <VideoCameraOutlined v-else-if="r.type === 3" />
              <RobotOutlined v-else-if="r.assistant" />
              <span v-else>{{ Array.from(r.sender_name || '?')[0] }}</span>
            </div>
            <div class="body">
              <div class="meta">
                <strong>{{ r.sender_name || '发送人未知' }}</strong>
                <small v-if="r.assistant" class="bot-label">助手回复</small>
                <button v-if="group === '*'" @click="choose(r.group_id)">{{ title(r.group_id) }}</button>
                <small v-if="source === 'all' || r.source === 'both'">{{ origin[r.source] || r.source }}</small>
                <small v-if="r.type === 25">引用</small>
                <time>{{ time(r.timestamp) }}</time>
              </div>
              <div v-if="isMedia(r)" class="medium">
                <b>{{ label(r.type) }}</b>
                <span v-if="r.media" :class="r.media.status">{{ states[r.media.status] || '状态未知' }}</span>
                <span v-else-if="r.legacy_video">早期下载提示 · 无原件</span>
                <span v-else>仅有记录</span>
                <span v-if="r.media?.available" class="published">原件已保存</span>
                <span v-else-if="r.media && r.media.status !== 'unavailable'">暂无原件</span>
                <span v-if="r.media?.size">{{ formatSize(r.media.size) }}</span>
                <span v-if="r.media?.error">{{ errors[r.media.error] || '处理异常' }}</span>
                <span v-if="r.media && r.media.attempts > 1">已尝试 {{ r.media.attempts }} 次</span>
              </div>
              <router-link
                v-if="appMeta?.tasks_enabled && r.type === 1 && r.media?.available"
                :to="{ path: '/tasks', query: { group: r.group_id, message: r.id } }"
              >
                用这张图创建任务
              </router-link>
              <OriginalMedia
                v-if="r.media?.available"
                :group="r.group_id"
                :id="r.id"
                :image="r.type === 1"
                :size="r.media.size"
              />
              <div v-if="r.content || !isMedia(r)" class="text">
                {{ r.content || label(r.type) }}{{ r.truncated ? '…' : '' }}
              </div>
              <button class="context" @click="open(r)">
                {{ r.truncated ? '查看全文和前后文' : '查看前后文' }} <RightOutlined />
              </button>
            </div>
          </article>
        </div>

        <footer>
          <span>{{ count(total(kind)) }} 条 · 第 {{ pages.length + 1 }} 页</span>
          <a-button size="small" :disabled="busy || !pages.length" @click="back">上一页</a-button>
          <a-button size="small" :disabled="busy || !next" @click="forward">下一页</a-button>
        </footer>
      </main>
    </section>

    <a-drawer :open="!!focus" :width="'min(560px, 100vw)'" title="群聊前后文" @close="focus = undefined">
      <p class="summary">{{ focus && title(focus.group_id) }} · 同群合并记录 · 北京时间</p>
      <a-spin v-if="loadingContext" />
      <a-alert v-else-if="contextError" type="error" :message="contextError" />
      <div v-for="r in context" :key="r.id" class="neighbor" :class="{ target: r.id === focus?.id }">
        <div class="meta">
          <strong>{{ r.sender_name || '群成员' }}</strong>
          <time>{{ time(r.timestamp) }}</time>
        </div>
        <div class="text">{{ r.content || label(r.type) }}</div>
      </div>
    </a-drawer>
  </PageContainer>
</template>

<script setup lang="ts">
import { computed, inject, nextTick, onMounted, ref } from 'vue';
import {
  AppstoreOutlined,
  LockOutlined,
  MessageOutlined,
  MoreOutlined,
  PictureOutlined,
  ReloadOutlined,
  RightOutlined,
  RobotOutlined,
  TeamOutlined,
  VideoCameraOutlined,
} from '@ant-design/icons-vue';
import OriginalMedia from '@/components/OriginalMedia.vue';
import PageContainer from '@/components/PageContainer.vue';
import { callApi, count, failure, time, type AppMeta, type Original } from '@/api/jiecha';
import { formatBytes as formatSize } from '@/utils/format';

const appMeta = inject<AppMeta>('appMeta');

const sources = [
  { label: '全部记录', value: 'all' },
  { label: '归档导入', value: 'main' },
  { label: '实时采集', value: 'desktop' },
];
const kinds = [
  { label: '全部', value: 'all', icon: AppstoreOutlined },
  { label: '文字', value: 'text', icon: MessageOutlined },
  { label: '图片', value: 'image', icon: PictureOutlined },
  { label: '视频', value: 'video', icon: VideoCameraOutlined },
  { label: '其他', value: 'other', icon: MoreOutlined },
];
const origin: Record<string, string> = {
  main: '归档导入',
  desktop: '实时采集',
  both: '已对账',
};
const states: Record<string, string> = {
  published: '已识别',
  failed: '识别失败',
  unavailable: '未取得文件',
  pending: '等待识别',
  ready: '待归档',
  orphaned: '未能关联',
};
const errors: Record<string, string> = {
  TimeoutError: '识别超时',
  RuntimeError: '识别服务异常',
  ValueError: '内容或格式校验失败',
  VisionTruncated: '识别输出超长',
  FilteredMedia: '未得到可用的识别文字',
  CalledProcessError: '解码失败',
  out_of_view: '已滑出可见区域',
  busy: '采集窗口已结束',
  no_export: '外部源未提供可用文件',
  copy_error: '复制或窗口复核失败',
  storage_error: '原件保存失败，等待重试',
  FileNotFoundError: '找不到文件',
  PermissionError: '无法访问文件',
  invalid_ready: '结果校验失败',
};

type Group = {
  id: string;
  title: string;
  first: number;
  last: number;
  gaps?: number;
  checked?: number;
  counts: Record<string, number>;
};
type Row = Original & {
  type: number;
  source: string;
  group_id: string;
  assistant?: boolean;
  truncated: boolean;
  legacy_video?: boolean;
  media?: { available: boolean; status: string; size?: number; attempts: number; error?: string };
};
type Cursor = number[] | null;
type Result = { groups: Group[]; items: Row[]; next: Cursor };

const groups = ref<Group[]>([]);
const rows = ref<Row[]>([]);
const source = ref('all');
const group = ref('*');
const kind = ref('all');
const term = ref('');
const draft = ref('');
const dates = ref<[string, string]>();
const pages = ref<Cursor[]>([]);
const next = ref<Cursor>(null);
const list = ref<HTMLElement>();
const busy = ref(false);
const error = ref('');
const focus = ref<Row>();
const context = ref<(Original & { type: number })[]>([]);
const loadingContext = ref(false);
const contextError = ref('');

const visible = computed(() => groups.value.filter((g) => group.value === '*' || g.id === group.value));
const sum = (items: Group[], key: string) => items.reduce((n, g) => n + (g.counts[key] ?? 0), 0);
const total = (key: string) => sum(visible.value, key);
const gaps = computed(() => visible.value.reduce((n, g) => n + (g.gaps || 0), 0));
const matched = computed(() => visible.value.filter((g) => g.counts[kind.value]));
const range = computed(() =>
  matched.value.length
    ? `${time(Math.min(...matched.value.map((g) => g.first)), false)} 至 ${time(
        Math.max(...matched.value.map((g) => g.last)),
        false,
      )}`
    : '',
);

function title(id: string) {
  const name = groups.value.find((g) => g.id === id)?.title || '群聊';
  return groups.value.filter((g) => g.title === name).length > 1 ? `${name} · ${id.slice(-6)}` : name;
}

const chosenTitle = ref('');
const options = computed(() => [
  { value: '*', label: '全部群聊', total: sum(groups.value, kind.value) },
  ...groups.value.map((g) => ({ value: g.id, label: title(g.id), total: g.counts[kind.value] })),
  ...(group.value !== '*' && !visible.value.length ? [{ value: group.value, label: chosenTitle.value, total: 0 }] : []),
]);

const label = (type: number) => ({ 1: '图片', 2: '语音', 3: '视频', 5: '表情' }[type] || '非文字消息');
const isMedia = (r: Row) => r.type === 1 || r.type === 3;
const day = (s: string) => Date.parse(`${s}T00:00:00+08:00`) / 1000;

let requestSeq = 0;

async function load(stack: Cursor[] = []) {
  const token = ++requestSeq;
  error.value = '';
  busy.value = true;
  rows.value = [];
  next.value = null;
  focus.value = undefined;
  try {
    const data = await callApi<Result>('records', group.value, {
      source: source.value,
      kind: kind.value,
      query: term.value,
      cursor: stack[stack.length - 1] ?? null,
      since: dates.value?.length ? day(dates.value[0]) : 0,
      until: dates.value?.length ? day(dates.value[1]) + 86400 : 0,
    });
    if (requestSeq !== token) return;
    groups.value = data.groups;
    rows.value = data.items;
    next.value = data.next;
    pages.value = stack;
    if (list.value) list.value.scrollTop = 0;
  } catch (e) {
    if (requestSeq === token) {
      error.value = failure(e);
      groups.value = [];
      pages.value = [];
    }
  } finally {
    if (requestSeq === token) busy.value = false;
  }
}

function forward() {
  if (next.value) void load([...pages.value, next.value]);
}

function back() {
  void load(pages.value.slice(0, -1));
}

function choose(id: string) {
  chosenTitle.value = title(id);
  group.value = id;
  void load();
}

function switchSource() {
  group.value = '*';
  groups.value = [];
  void load();
}

function search(value: string) {
  term.value = value.trim();
  void load();
}

function clear() {
  term.value = '';
  draft.value = '';
  dates.value = undefined;
  void load();
}

async function open(row: Row) {
  focus.value = row;
  context.value = [];
  contextError.value = '';
  loadingContext.value = true;
  try {
    const data = await callApi<typeof context.value>('context', row.group_id, { id: row.id });
    if (focus.value !== row) return;
    context.value = data;
    await nextTick();
    document.querySelector('.neighbor.target')?.scrollIntoView({ block: 'center' });
  } catch (e) {
    if (focus.value === row) contextError.value = failure(e);
  } finally {
    if (focus.value === row) loadingContext.value = false;
  }
}

onMounted(() => void load());
</script>

<style scoped>
.visibility,
.summary,
.meta,
.medium,
footer,
.rail-heading {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.archive {
  display: grid;
  grid-template-columns: clamp(210px, 21%, 300px) minmax(0, 1fr);
  overflow: hidden;
  color: var(--text-primary);
}
aside {
  background: var(--surface-subtle);
  border-right: 1px solid var(--border-subtle);
  padding: 12px;
  overflow: auto;
}
.rail-heading {
  font-weight: 600;
  padding: 6px 10px 14px;
  justify-content: space-between;
}
aside button {
  display: flex;
  align-items: center;
  gap: 9px;
  text-align: left;
  width: 100%;
  border-radius: 8px;
  padding: 12px 10px;
  font-size: 14px;
}
aside button span:nth-child(2) {
  text-overflow: ellipsis;
  white-space: nowrap;
  overflow: hidden;
}
aside button b {
  margin-left: auto;
  font-size: 12px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}
aside button:hover,
article:hover {
  background: var(--surface-hover);
}
aside button.selected,
.target {
  background: var(--color-accent-soft);
  color: var(--color-accent);
}
main {
  display: flex;
  flex-direction: column;
  height: max(550px, calc(100dvh - 168px));
}
.filters,
.types {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 18px 22px 0;
}
.filters {
  flex-wrap: wrap;
}
.mobile-groups {
  display: none;
}
.query {
  flex: 1;
  min-width: 190px;
}
.clear,
.context,
.meta button:hover {
  font-size: 12px;
  color: var(--color-accent);
}
.types {
  gap: clamp(12px, 2vw, 32px);
  overflow: auto;
  border-bottom: 1px solid var(--border-subtle);
}
.types button {
  display: flex;
  gap: 6px;
  align-items: center;
  flex: none;
  padding: 0 0 10px;
  border-bottom: 2px solid transparent;
  color: var(--text-secondary);
}
.types button.active {
  color: var(--color-accent);
  border-color: currentColor;
  font-weight: 600;
}
.types button span:not(.anticon) {
  font-size: 12px;
}
.summary {
  flex-wrap: wrap;
  gap: 3px 16px;
  margin: 10px 22px;
}
.keyword {
  overflow-wrap: anywhere;
  max-height: 54px;
  overflow: auto;
}
.timeline {
  flex: 1;
  min-height: 0;
  overflow: auto;
  scrollbar-gutter: stable;
}
.empty {
  padding: 50px 10px;
  text-align: center;
}
article {
  display: flex;
  gap: 12px;
  padding: 14px 22px;
  border-top: 1px solid var(--border-subtle);
}
.body {
  flex: 1;
  min-width: 0;
}
.avatar {
  width: 34px;
  height: 34px;
  display: grid;
  place-items: center;
  font-weight: 600;
  color: var(--color-accent);
  border-radius: 10px;
  background: var(--color-accent-soft);
}
.avatar.media,
.bot-label,
.published {
  color: var(--color-success);
  background: rgba(16, 185, 129, 0.1);
}
.avatar.bot {
  color: var(--color-warn);
  background: rgba(245, 158, 11, 0.12);
}
.meta,
.medium {
  flex-wrap: wrap;
  overflow-wrap: anywhere;
}
.meta strong {
  color: var(--text-primary);
  font-size: 14px;
}
.meta time {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
}
.meta small,
.medium span {
  font-size: 12px;
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--surface-subtle);
}
.meta .bot-label,
.medium .published {
  background: rgba(16, 185, 129, 0.1);
}
.medium {
  margin-top: 8px;
  gap: 5px;
}
.gap-note {
  color: var(--color-warn);
}
.failed,
.unavailable {
  color: var(--color-down);
}
.text {
  margin-top: 5px;
  font-size: 14px;
  line-height: 1.65;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.context {
  margin-top: 5px;
}
.context .anticon {
  font-size: 9px;
}
.neighbor {
  padding: 14px;
  border-bottom: 1px solid var(--border-subtle);
  border-radius: 8px;
}
footer {
  border-top: 1px solid var(--border-subtle);
  padding: 12px 20px;
}
footer span {
  margin-right: auto;
}
@media (max-width: 1000px) {
  .archive {
    display: block;
  }
  aside {
    display: none;
  }
  .mobile-groups {
    display: block;
    width: min(100%, 220px);
  }
  main {
    height: max(540px, calc(100dvh - 185px));
  }
}
@media (max-width: 660px) {
  .filters,
  .types {
    margin: 12px 12px 0;
    gap: 8px;
  }
  .mobile-groups,
  .filters :deep(.ant-picker) {
    width: 100%;
  }
  .filters :deep(.ant-picker) {
    flex: 1;
    min-width: 200px;
  }
  .types {
    justify-content: space-between;
  }
  .types button {
    font-size: 13px;
    gap: 3px;
  }
  .types button .anticon,
  .avatar {
    display: none;
  }
  .summary {
    margin: 7px 12px;
    gap: 2px 8px;
  }
  article,
  footer {
    padding: 12px;
  }
  .meta {
    gap: 4px 8px;
  }
  .meta time {
    font-size: 11px;
  }
}
</style>
