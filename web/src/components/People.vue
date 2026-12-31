<template>
  <div class="people">
    <aside class="jc-card box stack">
      <div class="line">
        <h2>本群成员</h2>
        <small>已建画像 {{ members.filter((m) => m.saved).length }} / {{ members.length }}</small>
      </div>
      <a-input v-model:value="filter" placeholder="搜索群名片、姓名或外号" allow-clear />
      <div class="list">
        <button
          v-for="m in matches"
          :key="m.person_id"
          class="person"
          :class="{ active: m.person_id === id }"
          :disabled="busy"
          @click="select(m.person_id)"
        >
          <span class="avatar">{{ initial(m.name) }}</span>
          <span class="min-w-0">
            <b class="block truncate1">
              {{ m.name }}<small v-if="m.gender && m.gender !== '未确认'"> · {{ m.gender }}</small>
            </b>
            <small class="block truncate1">
              {{ m.identity ? m.identity + ' · ' : '' }}{{ count(m.messages) }} 条发言
            </small>
          </span>
          <span class="tag" :class="{ ok: m.saved }">{{ sources[m.source] }}</span>
        </button>
        <div v-if="!busy && !matches.length" class="empty">没有匹配的成员</div>
      </div>
    </aside>

    <section v-if="doc" class="jc-card box stack">
      <div class="line">
        <div class="actions">
          <h2 class="copy">{{ doc.name }}</h2>
          <span class="tag" :class="{ ok: doc.saved && !doc.preview }">
            {{ doc.preview ? 'AI 预览 · 未保存' : sources[doc.source] }}
          </span>
        </div>
        <div class="actions">
          <template v-if="editing">
            <a-button :disabled="busy" @click="cancel">取消</a-button>
            <a-button type="primary" :disabled="!canSave" :loading="busy" @click="save">保存画像</a-button>
          </template>
          <template v-else>
            <a-button
              type="primary"
              :disabled="busy || noteDirty"
              :loading="busy && generating"
              @click="generate"
            >
              <ThunderboltOutlined /> {{ doc.saved ? '重新生成' : '生成画像' }}
            </a-button>
          </template>
        </div>
      </div>

      <div class="meta stack">
        <div v-if="aliases.length" class="copy">本群其他称呼 · {{ aliases.join('、') }}</div>
        <div class="actions">
          <span>{{ count(doc.messages) }} 条消息</span>
          <span>{{ count(doc.texts) }} 条文本</span>
          <span v-if="doc.messages">{{ time(doc.first_at, false) }} 至 {{ time(doc.last_at, false) }}</span>
        </div>
        <div v-if="coverage.count" class="actions">
          <b>画像引用 {{ coverage.count }} 条原话</b>
          <span>分布在 {{ coverage.days }} 天</span>
          <span>{{ time(coverage.start, false) }} 至 {{ time(coverage.end, false) }}</span>
        </div>
      </div>

      <section class="note" aria-label="我的备注">
        <div class="line">
          <div class="actions">
            <b>我的备注</b>
            <span class="tag">
              {{ !note.shared ? '仅本地留存' : note.excluded ? '已停止共享' : '本群 AI 可参考' }}
            </span>
          </div>
          <div v-if="noteEditing" class="actions">
            <a-button size="small" :disabled="busy" @click="cancelNote">取消</a-button>
            <a-button size="small" type="primary" :disabled="busy || !noteDirty" @click="saveNote">保存备注</a-button>
          </div>
          <a-button v-else size="small" :disabled="busy" @click="noteEditing = true">
            <EditOutlined /> {{ note.body ? '编辑备注' : '添加备注' }}
          </a-button>
        </div>
        <template v-if="noteEditing">
          <a-textarea
            v-model:value="noteDraft"
            :disabled="busy"
            aria-label="备注内容"
            :maxlength="2000"
            :auto-size="{ minRows: 3, maxRows: 10 }"
            placeholder="写下你对这位群成员的了解…"
          />
          <a-checkbox v-model:checked="noteShared" :disabled="busy">允许本群 AI 参考此备注</a-checkbox>
          <div class="line">
            <small>{{ noteDirty ? '生成画像前请先保存或取消备注。' : '清空后保存可删除备注。' }}</small>
            <small>{{ noteDraft.length }} / 2000</small>
          </div>
        </template>
        <template v-else-if="note.body">
          <div class="copy">{{ note.body }}</div>
          <small v-if="note.updated_at">更新于 {{ time(note.updated_at) }}</small>
        </template>
        <small v-if="note.shared && note.excluded && !noteEditing">备注含敏感信息或疑似指令，AI 已跳过整条备注。</small>
        <small v-else-if="noteShared">本群画像、试聊与自动回复可使用这条备注，群友可能从回答中了解其内容。</small>
        <small v-else>仅保存在本地，不提供给模型。更改范围不会撤回以前已生成的内容。</small>
      </section>

      <small v-if="generating" role="status">正在按时间抽取群消息，分别分析群内表现、措辞、兴趣和自述…</small>
      <div v-if="doc.preview" class="line">
        <small v-if="doc.sample_count">
          参考本人
          {{ doc.sample_count - doc.mention_count - (doc.reply_count ?? 0) - (doc.adjacent_count ?? 0) }} 条发言，
          <template v-if="doc.sample_days">覆盖 {{ doc.sample_days }} 天，</template>
          群友 @ {{ doc.mention_count }} 条、引用 {{ doc.reply_count ?? 0 }} 条、紧邻互动
          {{ doc.adjacent_count ?? 0 }} 条。{{ changed ? '保存后生效。' : '没有新的画像内容。' }}
        </small>
        <small v-else>未找到可分析的本人发言或群友互动，已保留原有内容。</small>
        <button v-if="doc.trace_id" class="link" @click="emit('trace', doc.trace_id)">查看生成过程</button>
      </div>

      <div v-if="!doc.preview" class="line">
        <small>姓名和外号按回车或离开输入框保存，性别选完即生效。</small>
        <span role="status" class="actions">
          <small v-if="saving">正在保存…</small>
          <template v-else-if="saveError">
            <small class="failed">未保存 · {{ saveError }}</small>
            <button class="link" @mousedown.prevent @click="flush()">重试</button>
            <button class="link" @mousedown.prevent @click="reloadMember">重新加载</button>
          </template>
          <small v-else-if="identityDirty">待保存</small>
          <small v-else-if="savedIdentity" class="changed">已保存</small>
        </span>
      </div>

      <div v-for="(label, key) in fields" :key="key" class="field">
        <div>
          <b>{{ label }}</b>
          <small v-if="key === 'nicknames'" class="block manual">逐个合并</small>
          <small v-else-if="fixed(key)" class="block manual">手动保留</small>
          <small v-else-if="key === 'gender' && doc.evidence.gender?.length" class="block changed">本人自述</small>
          <small v-else-if="doc.preview && original?.fields[key] !== doc.fields[key]" class="block changed">
            {{ original?.fields[key] ? 'AI 更新' : 'AI 补充' }}
          </small>
        </div>
        <div class="min-w-0">
          <template v-if="key === 'gender'">
            <a-radio-group v-model:value="genderChoice" :disabled="busy" aria-label="性别" @change="flush()">
              <a-radio-button value="">自动</a-radio-button>
              <a-radio-button v-for="option in ['男', '女', '其他', '未确认']" :key="option" :value="option">
                {{ option }}
              </a-radio-button>
            </a-radio-group>
            <small v-if="!genderChoice" class="block">自动结果 · {{ draft.gender || '未确认' }}</small>
            <small class="block">生成画像时仅采纳本群明确自述。手动选择「未确认」可停止推断，回复时用名字。</small>
          </template>
          <a-input
            v-else-if="key === 'name'"
            v-model:value="draft.name"
            :aria-label="label"
            :maxlength="600"
            :disabled="busy"
            placeholder="填写姓名"
            @blur="leaveText"
            @keydown.enter="confirmText"
          />
          <a-textarea
            v-else-if="key === 'nicknames'"
            v-model:value="draft.nicknames"
            :aria-label="label"
            :disabled="busy"
            :maxlength="600"
            :auto-size="{ minRows: 1, maxRows: 5 }"
            placeholder="多个外号用顿号分隔"
            @blur="leaveText"
            @keydown.enter="confirmText"
          />
          <div v-else-if="sections[key]?.length && editingField !== key && draft[key] === doc.fields[key]">
            <div class="line">
              <small>{{ key === 'background' ? '本人自述' : '根据本群发言归纳' }} · {{ doc.evidence[key].length }} 条依据</small>
              <button class="link" :disabled="busy" @click="editingField = key">编辑{{ label }}</button>
            </div>
            <details v-for="part in sections[key]" :key="part.text" class="observation">
              <summary>
                <span class="copy">{{ part.text }}</span>
                <small>{{ part.rows.length }} 条原话 · {{ part.days }} 天</small>
              </summary>
              <button v-for="r in part.rows" :key="r.id" class="origin" @click="emit('context', r.id)">
                <small>{{ time(r.timestamp) }} · 查看前后文</small>
                <div class="copy">{{ r.content }}</div>
              </button>
            </details>
          </div>
          <template v-else>
            <a-textarea
              v-model:value="draft[key]"
              :aria-label="label"
              :maxlength="600"
              :disabled="busy"
              :auto-size="{ minRows: 1, maxRows: 12 }"
              placeholder="未填写"
            />
            <div v-if="sections[key]?.length" class="line">
              <small>改动后保存会将整项设为手填，并解除本项的原话关联。</small>
              <button class="link" :disabled="busy" @click="draft[key] = doc.fields[key]; editingField = null">
                恢复原文
              </button>
            </div>
          </template>
          <small v-if="key === 'nicknames'" class="block">回复优先用第一个外号。用顿号分隔，删除后不会自动补回。</small>
          <small v-if="key === 'nicknames' && doc.manual_nicknames" class="block manual copy">
            已手填 · {{ doc.manual_nicknames }}
          </small>
          <small v-if="key === 'nicknames' && doc.evidence[key]?.length" class="block changed">
            其余称呼来自群记录，不能用来绑定发言账号
          </small>
          <div
            v-if="key === 'background' && !sections[key]?.length && doc.fields[key] === draft[key] && doc.claims?.length"
            class="stack"
          >
            <div v-for="(claim, i) in doc.claims" :key="i" class="actions">
              <small class="copy">{{ claim.内容 }}</small>
              <button v-for="(mid, j) in claim.依据" :key="mid" class="link" @click="emit('context', mid)">
                依据 {{ j + 1 }}
              </button>
            </div>
          </div>
          <details v-if="!sections[key]?.length && doc.evidence[key]?.length && doc.fields[key] === draft[key]">
            <summary class="link">{{ doc.evidence[key].length }} 条依据</summary>
            <button v-for="r in doc.evidence[key]" :key="r.id" class="origin" @click="emit('context', r.id)">
              <small>
                {{
                  r.interaction
                    ? interactions[r.interaction]
                    : r.mention
                      ? (r.sender_name || '群友') + ' @' + r.mention
                      : '本人发言'
                }}
                · {{ time(r.timestamp) }} · 查看前后文
              </small>
              <div class="copy">{{ r.content }}</div>
            </button>
          </details>
        </div>
      </div>

      <details v-if="doc.ledger?.length && !editing" class="ledger">
        <summary>逐句依据与更正 · {{ doc.ledger.length }} 条</summary>
        <small>按原话时间倒序。待复核、缺少依据和已失效的记录不作本人自述。</small>
        <div v-for="(fact, i) in timeline" :key="i" class="entry stack">
          <div class="actions">
            <b>{{ fact.字段 === 'event' ? fact.主题 : fields[fact.字段] }}</b>
            <span
              class="tag"
              :class="{
                ok: !fact.结束 && ['本人自述', '人工锁定', '逐句有依据'].includes(fact.状态),
                failed: fact.状态 === '本人否认',
              }"
            >
              {{ fact.状态 }}
            </span>
            <small>
              {{ time(fact.开始, false) }}{{ fact.结束 ? ' 至 ' + time(fact.结束, false) + ' · 已失效' : '' }}
            </small>
          </div>
          <div class="copy">{{ fact.内容 }}</div>
          <div v-if="fact.依据.length" class="actions">
            <small>{{ fact.作者 || '群聊记录' }}{{ fact.对象 ? ' → ' + fact.对象 : '' }}</small>
            <button v-for="(mid, j) in fact.依据" :key="mid" class="link" @click="emit('context', mid)">
              原话 {{ j + 1 }}
            </button>
          </div>
        </div>
      </details>

      <div v-if="!editing && doc.saved" class="line">
        <small>更新于 {{ time(doc.updated_at) }}</small>
        <a-button type="text" danger :disabled="busy" @click="reset">清空画像</a-button>
      </div>
    </section>

    <div v-else class="empty">
      <a-spin v-if="busy" />
      <span v-else>请选择成员查看画像</span>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { message, Modal } from 'ant-design-vue';
import { EditOutlined, ThunderboltOutlined } from '@ant-design/icons-vue';
import { useIdentitySave } from './useIdentitySave';
import {
  callApi,
  count,
  failure,
  fields,
  time,
  type Field,
  type Member,
  type MemberNote,
  type Profile,
  type Room,
} from '@/api/jiecha';

const props = defineProps<{ room: Room }>();
const emit = defineEmits<{ trace: [id: string]; context: [id: number]; dirty: [value: boolean] }>();

const interactions = {
  before: '群友在本人发言前说',
  after: '群友在本人发言后说',
  reply: '群友引用本人',
  answered: '本人引用群友',
} as const;
const sources = { none: '未建立', manual: '已保存', ai: 'AI 生成' } as const;

const members = ref<Member[]>([]);
const filter = ref('');
const doc = ref<Profile>();
const original = ref<Profile>();
const busy = ref(false);
const generating = ref(false);
const draft = ref({} as Profile['fields']);
const editingField = ref<Field | null>(null);
const dimensions = ['personality', 'background', 'interests', 'style'] as const;

const sections = computed(() => {
  const p = doc.value;
  const result: Partial<Record<Field, { text: string; rows: Profile['evidence'][Field]; days: number }[]>> = {};
  if (p) {
    for (const key of dimensions) {
      if (!p.evidence[key]?.some((r) => r.points?.length)) continue;
      result[key] = p.fields[key].split('\n').map((text) => {
        const rows = p.evidence[key].filter((r) => r.points?.includes(text)).sort((a, b) => b.timestamp - a.timestamp);
        return { text, rows, days: new Set(rows.map((r) => time(r.timestamp, false))).size };
      });
    }
  }
  return result;
});

const coverage = computed(() => {
  const p = doc.value;
  const rows = dimensions.flatMap((k) => (p && p.fields[k] === draft.value[k] ? p.evidence[k] ?? [] : []));
  const stamps = rows.map((r) => r.timestamp);
  return {
    count: new Set(rows.map((r) => r.id)).size,
    days: new Set(stamps.map((t) => time(t, false))).size,
    start: stamps.length ? Math.min(...stamps) : 0,
    end: stamps.length ? Math.max(...stamps) : 0,
  };
});

const note = ref<MemberNote>({ body: '', version: 0, updated_at: null, excluded: false, shared: false });
const noteEditing = ref(false);
const noteDraft = ref('');
const noteShared = ref(false);
const noteDirty = computed(() => noteDraft.value.trim() !== note.value.body || noteShared.value !== note.value.shared);
const genderChoice = ref('');

watch(
  genderChoice,
  (value) => {
    if (doc.value) draft.value.gender = value || (doc.value.evidence.gender?.length ? doc.value.fields.gender : '');
  },
  { flush: 'sync' },
);

const id = computed(() => doc.value?.person_id);
const timeline = computed(() => [...(doc.value?.ledger ?? [])].reverse());
const aliases = computed(() => doc.value?.aliases.filter((n) => n !== doc.value?.name) ?? []);
const matches = computed(() =>
  members.value.filter((m) =>
    [m.name, m.identity || '', ...m.aliases].some((n) => n.toLowerCase().includes(filter.value.toLowerCase().trim())),
  ),
);
const changed = computed(
  () =>
    (Object.keys(fields) as Field[]).some((k) => doc.value?.fields[k] !== original.value?.fields[k]) ||
    JSON.stringify(doc.value?.evidence) !== JSON.stringify(original.value?.evidence),
);

function fixed(key: Field) {
  if (key === 'gender') return !!genderChoice.value;
  const value = draft.value[key]?.trim();
  return Boolean(value && (doc.value?.fixed.includes(key) || value !== doc.value?.fields[key]));
}

const canSave = computed(() => Boolean(doc.value?.fields.nicknames) || Object.values(draft.value).some((s) => s.trim()));
const editing = computed(
  () => Boolean(doc.value?.preview) || dimensions.some((key) => doc.value && draft.value[key] !== doc.value.fields[key]),
);

const {
  flush,
  saving,
  error: saveError,
  saved: savedIdentity,
  dirty: identityDirty,
  clear,
} = useIdentitySave(props.room.id, doc, draft, genderChoice, (p) => {
  doc.value = original.value = p;
  members.value = members.value.map((m) => (m.person_id === p.person_id ? p : m));
});

const dirty = computed(() => noteDirty.value || editing.value || identityDirty.value || saving.value);
watch(dirty, (value) => emit('dirty', value), { flush: 'sync' });
defineExpose({ flushIdentity: flush });

function leaveText(event: FocusEvent) {
  if (busy.value) return;
  if (event.relatedTarget instanceof Element && event.relatedTarget.closest('[role="status"]')) return;
  void flush();
}

function confirmText(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  void flush();
}

const initial = (name: string) => Array.from(name || '?')[0];

function show(p: Profile) {
  clear();
  editingField.value = null;
  doc.value = p;
  draft.value = { ...p.fields, gender: p.fields.gender ?? '' };
  genderChoice.value = p.fixed.includes('gender') ? p.fields.gender : '';
  if (!p.preview) original.value = p;
}

async function cancel() {
  if (await flush()) show(original.value!);
}

function reloadMember() {
  if (window.confirm('放弃未保存的内容，重新加载这位成员的画像？')) return perform(() => openMember(id.value!));
}

function cancelNote() {
  noteDraft.value = note.value.body;
  noteShared.value = note.value.shared;
  noteEditing.value = false;
}

async function openMember(person: number) {
  const { note: savedNote, ...profile } = await callApi<Profile & { note: MemberNote }>('profile', props.room.id, {
    person,
  });
  note.value = savedNote;
  cancelNote();
  show(profile);
}

function saveNote() {
  return perform(async () => {
    note.value = await callApi<MemberNote>('save', props.room.id, {
      person: id.value,
      version: note.value.version,
      note: noteDraft.value,
      shared: noteShared.value,
    });
    cancelNote();
    message.success(note.value.body ? '备注已保存' : '备注已清空');
  });
}

async function perform(fn: () => Promise<void>) {
  busy.value = true;
  try {
    await fn();
  } catch (e) {
    message.error(failure(e));
  } finally {
    busy.value = false;
    generating.value = false;
  }
}

async function select(person: number) {
  if (person === id.value || !(await flush()) || busy.value) return;
  if (dirty.value && !window.confirm('切换成员会放弃未保存的修改，确定继续吗？')) return;
  return perform(() => openMember(person));
}

async function generate() {
  if (!(await flush()) || busy.value) return;
  generating.value = true;
  return perform(async () => show(await callApi<Profile>('generate', props.room.id, { person: id.value })));
}

function update(action: 'save' | 'reset', data: Record<string, unknown>) {
  const person = id.value;
  return perform(async () => {
    const p = await callApi<Profile>(action, props.room.id, { person, version: doc.value!.version, ...data });
    show(p);
    members.value = members.value.map((m) => (m.person_id === person ? p : m));
    message.success(action === 'save' ? '已保存本群画像' : '已清空本群画像');
  });
}

async function save() {
  if (!(await flush()) || busy.value) return;
  const p = doc.value!;
  const evidence = Object.fromEntries(
    (Object.keys(fields) as Field[])
      .filter((k) => k === 'nicknames' || p.fields[k] === draft.value[k].trim())
      .map((k) => [k, p.evidence[k]]),
  );
  if (genderChoice.value) delete evidence.gender;
  return update('save', { fields: draft.value, evidence, nickname_base: p.fields.nicknames });
}

async function reset() {
  if (!(await flush()) || busy.value) return;
  Modal.confirm({
    title: `清空「${doc.value!.name}」在本群的画像？`,
    content: '我的备注、群聊原文和其他群的画像将保留。',
    okText: '清空',
    cancelText: '取消',
    okType: 'danger',
    onOk: () => update('reset', {}),
  });
}

onMounted(() =>
  perform(async () => {
    members.value = await callApi<Member[]>('members', props.room.id);
    if (members.value.length) await openMember(members.value[0].person_id);
  }),
);
</script>

<style scoped>
.ledger {
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 12px;
}
.ledger summary {
  cursor: pointer;
  font-weight: 600;
}
.ledger[open] summary {
  margin-bottom: 8px;
}
.ledger .entry {
  border-top: 1px solid var(--border-subtle);
  padding: 10px 0;
  margin-top: 8px;
  gap: 5px;
}
.people {
  display: grid;
  grid-template-columns: minmax(260px, 30%) minmax(0, 1fr);
  align-items: start;
  gap: 16px;
}
.person {
  display: grid;
  grid-template-columns: 36px 1fr auto;
  gap: 9px;
  width: 100%;
  align-items: center;
  text-align: left;
  padding: 10px;
  border-radius: 10px;
}
.avatar {
  display: grid;
  place-items: center;
  width: 36px;
  height: 36px;
  font-weight: 600;
  color: var(--color-accent);
  background: var(--color-accent-soft);
  border-radius: 12px;
}
.list {
  overflow: auto;
  max-height: calc(100dvh - 340px);
  min-height: 180px;
}
.person:hover {
  background: var(--surface-hover);
}
.active,
.meta {
  background: var(--color-accent-soft);
}
.active .avatar {
  color: white;
  background: var(--color-accent);
}
.meta.stack {
  padding: 12px;
  border-radius: 10px;
  font-size: 13px;
  gap: 6px;
}
.note {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
}
.note .copy {
  max-height: 16em;
  overflow: auto;
}
.field {
  display: grid;
  grid-template-columns: 96px minmax(0, 1fr);
  border-bottom: 1px solid var(--border-subtle);
  padding: 0 0 14px;
  line-height: 1.75;
}
.observation {
  padding: 8px 0;
}
.observation + .observation {
  border-top: 1px dashed var(--border-subtle);
}
.observation summary {
  cursor: pointer;
  margin: 0;
}
.observation summary small {
  display: inline-block;
  margin-left: 8px;
  color: var(--color-accent);
}
.observation[open] summary {
  margin-bottom: 6px;
}
.manual {
  color: var(--color-accent);
}
.changed {
  color: var(--color-success, #168655);
}
summary {
  margin-top: 5px;
}
@media (max-width: 800px) {
  .people {
    grid-template-columns: 100%;
  }
  .list {
    max-height: 150px;
    min-height: 0;
  }
  .field {
    grid-template-columns: 1fr;
    gap: 6px;
  }
}
</style>
