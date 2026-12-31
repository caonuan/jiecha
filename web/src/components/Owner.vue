<template>
  <a-alert v-if="error" type="error" show-icon :message="error" />
  <a-spin v-if="!loaded && !error" />
  <div v-if="loaded" class="owner">
    <section v-if="saved && doc" class="jc-card box stack">
      <div class="line">
        <div class="actions">
          <h2>{{ saved.label }}</h2>
          <span v-if="doc.preview" class="tag">分析预览 · 未保存</span>
          <span v-else class="tag ok">版本 {{ saved.version }}</span>
          <button v-if="!editing" class="link phone" @click="toneBox?.scrollIntoView({ behavior: 'smooth' })">
            调整口吻
          </button>
        </div>
        <div class="actions">
          <template v-if="editing">
            <a-button :disabled="busy" @click="cancel">取消</a-button>
            <a-button type="primary" :loading="task === 'owner_save'" :disabled="busy || !modified" @click="save">
              保存画像
            </a-button>
          </template>
          <template v-else>
            <a-button :disabled="busy" @click="editing = true"><EditOutlined />编辑</a-button>
            <a-button type="primary" :loading="task === 'owner_generate'" :disabled="busy" @click="generate">
              <ThunderboltOutlined />重新分析
            </a-button>
          </template>
        </div>
      </div>

      <details class="scope">
        <summary>{{ doc.groups.length }} 个群 · {{ count(total) }} 条本人文字与回复 · {{ span }}</summary>
        <div v-for="(g, i) in doc.groups" :key="i" class="line">
          <span class="copy">{{ g.title }}</span>
          <small>{{ count(g.count) }} 条</small>
        </div>
      </details>

      <small v-if="doc.preview">
        本次抽样 {{ doc.samples }} 条，更新 {{ doc.updated?.length }} 项。展开依据可核对群名和原文。保存后生效。
      </small>
      <small v-else>
        姓名、外号由你填写。其他手填项也会保留，清空并保存后 AI 可以再补。私人画像严格留在本地，不会带进群聊回复。
      </small>

      <div v-for="(label, k) in labels" :key="k" class="field">
        <div>
          <b>{{ label }}</b>
          <small
            v-if="draft[k]?.trim() && (doc.fixed.includes(k) || draft[k].trim() !== doc.fields[k])"
            class="field-note"
          >
            手动保留
          </small>
          <small v-else-if="doc.updated?.includes(k)" class="field-note">AI 更新</small>
        </div>
        <div class="min-w-0">
          <a-textarea
            v-if="editing"
            v-model:value="draft[k]"
            :aria-label="label"
            :maxlength="1200"
            :disabled="busy"
            :auto-size="{ minRows: 1, maxRows: 9 }"
            :placeholder="k === 'nicknames' ? '多个称呼用顿号隔开' : '未填写'"
          />
          <div v-else-if="doc.fields[k]" class="copy">{{ doc.fields[k] }}</div>
          <small v-else>未填写</small>

          <details v-if="doc.preview && saved.fields[k] !== doc.fields[k]">
            <summary class="link">对照原内容</summary>
            <div class="copy">{{ saved.fields[k] || '未填写' }}</div>
            <button class="link" :disabled="busy" @click="keep(k)">沿用原内容</button>
          </details>

          <details v-if="doc.evidence[k]?.length && draft[k] === doc.fields[k]">
            <summary class="link">{{ doc.evidence[k]?.length }} 条依据</summary>
            <div v-for="(r, i) in doc.evidence[k]" :key="i" class="origin">
              <small>{{ r.group }} · {{ time(r.timestamp) }} · {{ r.incoming ? '群友 @' : '本人发言' }}</small>
              <div class="copy">{{ r.content }}</div>
            </div>
          </details>
        </div>
      </div>

      <div class="line">
        <small>分析于 {{ time(doc.analyzed) }}</small>
        <button v-if="saved.report" class="link" @click="report = true">查看初始完整报告</button>
      </div>
    </section>

    <section v-else class="jc-card box stack">
      <h2>本人跨群画像（尚未初始化）</h2>
      <p class="muted" style="margin: 0">
        绑定你在已导入群聊中的唯一成员身份后，可在本地跨群整理个人画像与版本历史。个人画像严格保留在本机，不会带入群聊回复。右侧「助手口吻」可随时独立调整，无需先初始化画像。
      </p>
      <template v-if="candidates.length">
        <div class="init-row">
          <a-select
            v-model:value="selectedCandidate"
            show-search
            option-filter-prop="label"
            placeholder="选择你在群里的名称"
            style="min-width: 260px; flex: 1"
            :options="candidateOptions"
          />
          <a-button
            type="primary"
            :disabled="!selectedCandidate || busy"
            :loading="task === 'owner_init'"
            @click="initOwner"
          >
            绑定并初始化
          </a-button>
        </div>
        <small>仅展示在已导入群中能唯一对应到单个账号的成员名；初始化后即可点击「重新分析」由本地模型生成画像。</small>
      </template>
      <a-alert
        v-else
        type="info"
        show-icon
        message="尚未发现可绑定的群成员记录"
        description="请先使用命令行导入至少一份 ChatLab 群聊导出（例如 python3 -m jiecha import examples/chatlab），再刷新此页面。"
      />
    </section>

    <aside class="stack">
      <section ref="toneBox" class="jc-card box stack">
        <div class="line">
          <h2>助手口吻</h2>
          <span class="tag" :class="{ ok: !toneDirty }">{{ toneDirty ? '未应用' : '使用中' }}</span>
        </div>
        <small>只将下方口吻用于试聊与自动回复。不要填个人信息。改动不影响原文直发或外部任务。</small>
        <a-textarea
          v-model:value="tone"
          aria-label="助手口吻"
          :maxlength="400"
          :disabled="busy"
          :auto-size="{ minRows: 3, maxRows: 9 }"
        />
        <div class="line">
          <button class="link" :disabled="busy" @click="tone = defaultTone">填入默认口吻</button>
          <button v-if="toneDirty" class="link" :disabled="busy" @click="tone = currentTone.text">撤销修改</button>
        </div>
        <label for="tone-question">试一句</label>
        <a-input
          id="tone-question"
          v-model:value="question"
          :maxlength="240"
          :disabled="busy"
          @press-enter="previewTone"
        />
        <div v-if="example" class="example copy">{{ example.answer }}</div>
        <small>独立预览，不读聊天记录，不会发送给任何外部群。{{ toneDirty && !example ? '应用前请先预览。' : '' }}</small>
        <div class="actions">
          <a-button
            :disabled="busy || !tone.trim() || !question.trim()"
            :loading="task === 'tone_preview'"
            @click="previewTone"
          >
            预览口吻
          </a-button>
          <a-button
            type="primary"
            :disabled="busy || !toneDirty || !example"
            :loading="task === 'tone_apply'"
            @click="applyTone"
          >
            应用口吻
          </a-button>
        </div>
      </section>

      <section v-if="saved" class="jc-card box stack">
        <h2>画像历史</h2>
        <small>可恢复之前的画像版本，不改变已应用的助手口吻。</small>
        <div v-for="h in saved.history" :key="h.version" class="line">
          <div>
            版本 {{ h.version }} <small>{{ time(h.stamp) }}</small>
          </div>
          <span v-if="h.version === saved.version" class="tag ok">当前</span>
          <button v-else class="link" :disabled="busy || editing" @click="restore(h.version)">恢复</button>
        </div>
      </section>
    </aside>

    <a-drawer v-if="report && saved" open title="初始完整报告" :width="'min(760px, 100vw)'" @close="report = false">
      <div class="report">
        <template v-for="(line, i) in saved.report.split('\n')" :key="i">
          <h3 v-if="line.startsWith('#')">{{ line.replace(/^#+ /, '') }}</h3>
          <p v-else-if="line && !line.startsWith('|---')">
            {{ line.replace(/\*\*/g, '').replace(/^\||\|$/g, '').replace(/ \| /g, ' · ') }}
          </p>
        </template>
      </div>
    </a-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { message, Modal } from 'ant-design-vue';
import { EditOutlined, ThunderboltOutlined } from '@ant-design/icons-vue';
import { callApi, count, failure, time } from '@/api/jiecha';

const labels = {
  summary: '整体印象',
  name: '姓名',
  nicknames: '外号和称呼',
  background: '基本情况',
  personality: '性格特点',
  interests: '兴趣和话题',
  social: '群内互动',
  humor: '幽默方式',
  style: '说话习惯',
} as const;

type Key = keyof typeof labels;
type Fields = Record<Key, string>;
type Tone = { text: string; version: number; updated: number };
type Candidate = { label: string; messages: number; groups: number };
type Portrait = {
  fields: Fields;
  fixed: Key[];
  groups: { title: string; count: number; first: number; last: number }[];
  analyzed: number;
  evidence: Partial<Record<Key, { group: string; timestamp: number; incoming: boolean; content: string }[]>>;
  updated?: Key[];
  preview?: string;
  samples?: number;
};
type SavedOwner = Portrait & {
  initialized: true;
  label: string;
  version: number;
  history: { version: number; stamp: number }[];
  tone: Tone;
  default_tone: string;
  report: string;
};
type UninitializedOwner = {
  initialized: false;
  candidates: Candidate[];
  tone: Tone;
  default_tone: string;
};
type OwnerPayload = SavedOwner | UninitializedOwner;

const emit = defineEmits<{ dirty: [value: boolean] }>();

const toneBox = ref<HTMLElement>();
const loaded = ref(false);
const saved = ref<SavedOwner>();
const candidates = ref<Candidate[]>([]);
const selectedCandidate = ref<string>();
const currentTone = ref<Tone>({ text: '', version: 0, updated: 0 });
const defaultTone = ref('');
const doc = ref<Portrait>();
const draft = ref({} as Fields);
const task = ref('');
const error = ref('');
const editing = ref(false);
const report = ref(false);
const tone = ref('');
const question = ref('我现在用着也不卡，要不要换个新的？');
const example = ref<{ answer: string; preview: string }>();

const busy = computed(() => Boolean(task.value));
const candidateOptions = computed(() =>
  candidates.value.map((c) => ({
    value: c.label,
    label: `${c.label}（${count(c.messages)} 条文字 · ${c.groups} 个群）`,
  })),
);
const total = computed(() => doc.value?.groups.reduce((n, g) => n + g.count, 0));
const span = computed(() => {
  const groups = doc.value?.groups;
  if (!groups?.length) return '—';
  const firsts = groups.map((g) => g.first).filter((n) => Number.isFinite(n));
  const lasts = groups.map((g) => g.last).filter((n) => Number.isFinite(n));
  if (!firsts.length || !lasts.length) return '—';
  return `${time(Math.min(...firsts), false)} 至 ${time(Math.max(...lasts), false)}`;
});
const modified = computed(
  () =>
    Boolean(doc.value?.preview) ||
    (saved.value != null && (Object.keys(labels) as Key[]).some((k) => draft.value[k] !== saved.value?.fields[k])),
);
const toneDirty = computed(() => loaded.value && tone.value.trim() !== currentTone.value.text);

watch([tone, question], () => {
  example.value = undefined;
});
watch(
  () => modified.value || toneDirty.value,
  (value) => emit('dirty', value),
);

function show(value: Portrait) {
  doc.value = value;
  draft.value = { ...value.fields };
  editing.value = Boolean(value.preview);
}

function applyPayload(payload: OwnerPayload) {
  currentTone.value = payload.tone;
  defaultTone.value = payload.default_tone;
  tone.value = payload.tone.text;
  if (payload.initialized) {
    saved.value = payload;
    candidates.value = [];
    show(payload);
  } else {
    saved.value = undefined;
    doc.value = undefined;
    candidates.value = payload.candidates;
    selectedCandidate.value = payload.candidates[0]?.label;
  }
  loaded.value = true;
}

function cancel() {
  if (saved.value) show(saved.value);
}

function keep(k: Key) {
  if (saved.value) draft.value[k] = saved.value.fields[k];
}

async function request<T>(action: string, data: Record<string, unknown>, done: (result: T) => void) {
  if (busy.value) return;
  task.value = action;
  error.value = '';
  try {
    done(await callApi<T>(action, undefined, data));
  } catch (e) {
    error.value = failure(e);
    message.error(error.value);
  } finally {
    task.value = '';
  }
}

function initOwner() {
  if (!selectedCandidate.value) return;
  return request<SavedOwner>('owner_init', { label: selectedCandidate.value }, (r) => {
    applyPayload(r);
    message.success('已绑定本人身份，可点击「重新分析」生成初始画像');
  });
}

function generate() {
  return request<Portrait>('owner_generate', { version: saved.value!.version }, show);
}

function write(action: string, data: Record<string, unknown>) {
  return request<SavedOwner>(action, { version: saved.value!.version, ...data }, (r) => {
    applyPayload(r);
    message.success('已保存本人画像');
  });
}

function save() {
  const editable = Object.fromEntries((Object.keys(labels) as Key[]).map((k) => [k, draft.value[k] ?? '']));
  return write('owner_save', { fields: editable, preview: doc.value?.preview || null });
}

function restore(previous: number) {
  Modal.confirm({
    title: `恢复到版本 ${previous}？`,
    content: '当前版本会留在历史中。',
    okText: '恢复',
    cancelText: '取消',
    onOk: () => write('owner_restore', { previous }),
  });
}

function previewTone() {
  if (!tone.value.trim() || !question.value.trim()) return;
  example.value = undefined;
  return request<{ answer: string; preview: string }>(
    'tone_preview',
    { version: currentTone.value.version, text: tone.value, question: question.value },
    (r) => {
      example.value = r;
    },
  );
}

function applyTone() {
  if (!example.value) return;
  return request<Tone>(
    'tone_apply',
    { version: currentTone.value.version, text: tone.value, preview: example.value.preview },
    (r) => {
      currentTone.value = r;
      if (saved.value) saved.value.tone = r;
      tone.value = r.text;
      example.value = undefined;
      message.success('试聊与自动回复将使用新口吻');
    },
  );
}

onMounted(() => request<OwnerPayload>('owner', {}, applyPayload));
</script>

<style scoped>
.owner {
  display: grid;
  grid-template-columns: minmax(0, 1.8fr) minmax(320px, 1fr);
  gap: 18px;
  align-items: start;
}
.init-row {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
}
.owner .field {
  display: grid;
  grid-template-columns: 96px minmax(0, 1fr);
  gap: 12px;
  line-height: 1.75;
  padding-bottom: 15px;
  border-bottom: 1px solid var(--border-subtle);
}
.owner .field-note {
  display: block;
  color: var(--color-accent);
}
.scope,
.example {
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--color-accent-soft);
}
.scope summary {
  font-size: 13px;
  cursor: pointer;
  color: var(--color-accent);
}
.scope .line,
.field summary {
  margin-top: 8px;
}
aside section {
  scroll-margin-top: 80px;
}
.owner button:disabled {
  cursor: default;
  opacity: 0.45;
}
.report {
  line-height: 1.8;
  overflow-wrap: anywhere;
}
.report h3 {
  margin: 20px 0 8px;
  font-size: 16px;
  font-weight: 600;
}
.report p {
  margin: 8px 0;
}
.phone {
  display: none;
}
@media (max-width: 980px) {
  .phone {
    display: inline;
  }
  .owner {
    grid-template-columns: minmax(0, 1fr);
  }
  .owner aside {
    grid-row: 2;
  }
}
@media (max-width: 600px) {
  .owner .field {
    grid-template-columns: minmax(0, 1fr);
    gap: 4px;
  }
  .owner .box {
    padding: 14px;
  }
}
</style>
