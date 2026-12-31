<template>
  <a-drawer open title="AI 调用跟踪" :width="'min(740px, 100vw)'" @close="$emit('close')">
    <a-spin v-if="!r && !error" />
    <a-alert v-if="error" type="error" :message="error" />
    <div v-if="r" class="wx stack">
      <div class="line">
        <div class="actions">
          <span class="tag" :class="r.status">{{ statuses[r.status] }}</span>
          <b>{{ kinds[r.kind] }}</b>
          <small>{{ r.group_title }}</small>
          <small>{{ time(r.stamp) }}</small>
        </div>
        <button v-if="r.kind === 'chat' && r.status === 'ok'" class="link" @click="$emit('resume', r.thread)">
          回到这段试聊
        </button>
        <button v-if="r.status === 'running'" class="link" @click="load">刷新进度</button>
      </div>

      <div v-if="r.kind === 'desktop'" class="stack">
        <div class="actions">
          <b>{{ r.sender || '发送人未知' }}</b>
          <small>{{ r.trigger }}</small>
          <span class="tag" :class="{ ok: r.delivery === 'sent' || r.late_echo }">{{ deliveryLabel(r) }}</span>
          <small v-if="r.delivery_stamp">{{ time(r.delivery_stamp) }}</small>
          <button v-if="r.delivery === 'pending' && r.status !== 'running'" class="link" @click="load">刷新进度</button>
        </div>
        <div class="copy">{{ r.question }}</div>
        <div v-if="r.sent_text" class="answer copy">
          <b>实际发送回复</b><br />{{ r.sent_text }}
        </div>
      </div>
      <div v-else class="copy">{{ r.question }}</div>

      <div v-if="canCapture" class="stack">
        <div class="actions">
          <span v-if="capturedId" class="tag ok">已脱敏收进回归题库（{{ capturedId }}）</span>
          <button v-else class="link" @click="capOpen = !capOpen">
            {{ capOpen ? '收起收录表单' : '觉得这句不好 · 脱敏收进回归题库' }}
          </button>
        </div>
        <div v-if="capOpen && !capturedId" class="capture-box stack">
          <small class="muted">收录时会自动隐藏群友名片、别名与敏感信息，后续评测可直接拿这道题回归验证。</small>
          <a-input v-model:value="capTitle" :maxlength="60" placeholder="一句话概括哪里不好（如：起哄排榜太扫兴）" />
          <a-textarea
            v-model:value="capNote"
            :maxlength="200"
            :rows="2"
            placeholder="希望以后怎么改（如：顺着起哄接梗，不要说没数据没法排）"
          />
          <div class="line">
            <a-select v-model:value="capDim" style="min-width: 220px" :options="dimOptions" />
            <a-checkbox v-model:checked="capNoBuzzkill">禁止扫兴/推脱话术</a-checkbox>
          </div>
          <div class="actions">
            <a-button type="primary" size="small" :loading="capSaving" @click="saveCapture">脱敏并收录</a-button>
            <a-button size="small" @click="capOpen = false">取消</a-button>
          </div>
        </div>
      </div>

      <div class="metrics">
        <div><small>处理耗时</small>{{ latency(r.elapsed) }}</div>
        <div><small>模型请求</small>{{ r.calls }} 次</div>
        <div><small>输入 tokens</small>{{ count(r.input_tokens) }}</div>
        <div><small>输出 tokens</small>{{ count(r.output_tokens) }}</div>
      </div>

      <div v-if="r.answer && r.answer !== r.sent_text" class="answer copy">
        <template v-if="r.kind === 'desktop'"><b>生成内容</b><br /></template>
        {{ format(r.answer) }}
      </div>

      <div v-if="r.steps?.some((s) => s.event === 'delivery')" class="actions">
        <template v-for="(s, idx) in r.steps" :key="idx">
          <small v-if="s.event === 'dialogue' && s.data.queue_ms != null">排队 {{ latency(s.data.queue_ms) }}</small>
          <small v-if="s.event === 'delivery'">投递检查 {{ latency(s.data.duration) }}</small>
          <span v-if="s.data.late_echo" class="tag ok">后续已核对出站消息</span>
        </template>
      </div>

      <div
        v-for="(s, idx) in (r.steps || []).filter((step) => step.event === 'chain' && step.data.quote)"
        :key="'quote-' + idx"
        class="answer copy"
      >
        <b>本轮引用 · {{ s.data.author }}</b><br />{{ s.data.quote }}
      </div>

      <h2>执行过程</h2>
      <details v-for="(s, i) in r.steps" :key="i" :open="expanded.has(i)" @toggle="toggle($event, i)">
        <summary>
          <span class="step">{{ i + 1 }}</span>
          <div class="min-w-0">
            <b>{{ describe(s) }}</b>
            <small v-if="s.data.model" class="block truncate1">{{ s.data.model }}</small>
            <small v-else-if="s.data.query" class="block truncate1">{{ s.data.query }}</small>
          </div>
          <small>+{{ latency(s.ms) }}</small>
          <DownOutlined />
        </summary>
        <div v-if="expanded.has(i)" class="body stack">
          <template v-if="s.event === 'model' || s.event === 'embedding'">
            <div class="copy muted">
              {{ s.data.model }} · {{ latency(s.data.duration) }} · 输入 {{ count(s.data.prompt) }} / 输出
              {{ count(s.data.completion) }} tokens
            </div>
            <p v-if="s.data.error" class="failed">{{ s.data.error }}</p>
            <div v-for="(m, j) in s.data.messages" :key="j">
              <b>{{ roles[m.role] || m.role }}</b>
              <pre>{{ format(m.content) }}</pre>
            </div>
            <div v-if="s.data.query">
              <b>向量化文本</b>
              <pre>{{ format(s.data.query) }}</pre>
            </div>
            <div v-if="s.data.output">
              <b>模型输出 · {{ s.data.finish }}</b>
              <pre>{{ format(s.data.output) }}</pre>
            </div>
          </template>

          <template v-else-if="s.event === 'audit'">
            <div class="actions">
              <span v-for="reason in s.data.excluded || []" :key="reason" class="tag">
                {{ exclusions[reason] || reason }}
              </span>
            </div>
            <div v-for="claim in s.data.citations || []" :key="claim.sentence" class="actions">
              <b>草稿第 {{ claim.sentence + 1 }} 句</b>
              <template v-for="n in claim.sources || []" :key="n">
                <button v-if="s.data.message_ids?.[n]" class="link" @click="$emit('context', s.data.message_ids[n])">
                  原话 #{{ s.data.message_ids[n] }}
                </button>
                <small v-else>见本轮统计或自述</small>
              </template>
            </div>
            <small>{{ s.data.semantic ? '逐句核对所选证据，再检查人物与称呼' : '已检查人物、称呼、隐私和操作描述' }}</small>
          </template>

          <template v-else-if="Array.isArray(s.data.rows)">
            <pre v-if="s.data.query || s.data.operation">{{ format(withoutRows(s.data)) }}</pre>
            <small v-if="!s.data.rows.length">没有匹配记录</small>
            <div v-for="(row, j) in s.data.rows" :key="j">
              <template v-if="row.content && !row.kind">
                <div class="line">
                  <b>{{ row.sender_name || '群成员' }}</b>
                  <small>{{ time(row.timestamp) }}</small>
                  <button v-if="row.id > 0 && s.event === 'search'" class="link" @click="$emit('context', row.id)">
                    查看原文
                  </button>
                </div>
                <div class="copy">{{ row.content }}</div>
                <details v-if="row.context">
                  <summary>看片段</summary>
                  <pre>{{ row.context }}</pre>
                </details>
              </template>
              <pre v-else>{{ format(row) }}</pre>
            </div>
          </template>

          <pre v-else>{{ format(withoutRows(s.data)) }}</pre>
        </div>
      </details>
    </div>
  </a-drawer>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { message } from 'ant-design-vue';
import { DownOutlined } from '@ant-design/icons-vue';
import {
  callApi,
  count,
  deliveryLabel,
  evalDimensions,
  failure,
  kinds,
  latency,
  statuses,
  time,
  type Step,
  type Trace,
} from '@/api/jiecha';

const props = defineProps<{ group: string; id: string }>();
defineEmits<{ close: []; resume: [id: string]; context: [id: number] }>();

const r = ref<Trace>();
const error = ref('');
const expanded = ref(new Set<number>());
const capOpen = ref(false);
const capSaving = ref(false);
const capturedId = ref('');
const capTitle = ref('');
const capNote = ref('');
const capDim = ref('banter_wit');
const capNoBuzzkill = ref(false);

const dimOptions = Object.entries(evalDimensions).map(([value, label]) => ({ value, label }));
const canCapture = computed(
  () =>
    !!r.value &&
    (r.value.kind === 'desktop' || r.value.kind === 'chat') &&
    r.value.status === 'ok' &&
    r.value.delivery !== 'skipped' &&
    Boolean(r.value.sent_text || r.value.answer),
);

async function saveCapture() {
  if (!r.value) return;
  const title = capTitle.value.trim();
  const note = capNote.value.trim();
  if (!title || !note) {
    message.warning('请先填写标题和期望改法');
    return;
  }
  capSaving.value = true;
  try {
    const res = await callApi<{ id: string }>('eval_capture', undefined, {
      run_id: r.value.id,
      title,
      note,
      dimension: capDim.value,
      no_buzzkill: capNoBuzzkill.value,
    });
    capturedId.value = res.id;
    capOpen.value = false;
    message.success(`已脱敏收进回归题库（${res.id}）`);
  } catch (e) {
    message.error(failure(e));
  } finally {
    capSaving.value = false;
  }
}

function toggle(e: Event, index: number) {
  if ((e.target as HTMLDetailsElement).open) expanded.value.add(index);
  else expanded.value.delete(index);
}

const roles: Record<string, string> = {
  system: '系统提示词',
  user: '用户输入与上下文',
  assistant: '助手历史回复',
};

const exclusions: Record<string, string> = {
  unperformed_action: '没有操作记录',
  private_or_role: '隐私或角色未经核实',
  ambiguous_name: '称呼有歧义',
  identity: '身份不一致',
  wrong_subject: '提问人与对象混淆',
  style_only: '模仿夹带经历或旧笑话',
  corrected: '本人已否认',
  no_self_evidence: '缺少本人原话',
  no_source: '原话不支持',
  review_unavailable: '复核未完成',
  missing_proof: '未找到证据',
  audit_failed: '复核未通过',
  身份指代: '身份指代有误',
  私事: '涉及隐私或未核实私事',
  无据: '缺少原文依据',
  编造: '包含未证实编造内容',
  脱离语境: '脱离当前对话语境',
  能力: '超出实际能力表述',
  纠错: '未妥善处理纠偏反馈',
  比较: '缺少全群统计依据',
  正文: '格式或语言不适合直接发送',
};

const stops: Record<string, string> = {
  finish: '证据收集完成',
  no_new_evidence: '连续未找到新证据',
  repeated_action: '重复操作',
  round_limit: '已达轮数上限',
  time_limit: '已达时间上限',
  planner_unavailable: '规划不可用',
  tool_unavailable: '工具不可用',
  keyword_fallback: '按原问题检索',
  no_archive: '本群尚未归档',
  unrelated_member: '超出点名范围',
};

const labels: Record<string, string> = {
  direct: '直接回答',
  memory: '核对本人自述与更正',
  cadence: '提取本人说话习惯',
  model: '调用语言模型',
  embedding: '生成检索向量',
  search: '检索群记录',
  context: '展开前后文',
  read: '读取消息',
  profile: '查询成员画像',
  profile_samples: '画像依据与手动保留项',
  finish: '生成回答',
  plan: '分析提问',
  recent: '近期群消息',
  profiles: '参考画像',
  clarify: '需要更多信息',
  speaker: '核对提问人',
  subject: '识别点名对象',
  targets: '本轮提及的成员',
  names: '已按首个外号校正称呼',
  stats: '本群发言统计',
  relation: '核对人物关系',
  fact_check: '已移除缺少依据的说法',
  delivery: '投递检查',
  archive: '群档案关联',
  coverage: '时间覆盖',
  retry: '重新生成',
  blocked: '范围检查未通过',
  failed: '生成失败',
  error: '调用异常',
  invalid: '参数无效',
  summary: '分段归纳',
  stop: '结束检索',
  intent: '理解意图',
  intent_fallback: '意图解析降级保护',
  link: '关联连续提问',
  feedback: '识别纠偏反馈',
  sources: '筛选引用依据',
  inherited: '继承引用原问范围',
  past_conversation: '限定已结束时段查档',
  display_clues: '同名待对账线索',
  timeline: '逐字核对时间锚点',
  identity_revision: '核对认错人纠偏',
  hypothesis: '识别纯逻辑假设题',
  style_selection: '评选模仿口吻候选',
  summary_days: '分日概览归纳',
  revision: '终稿校对修订',
  selection: '保留有效句子',
  repair: '按边界重新组织回复',
  assessment: '发送前质量复核',
  evidence_check: '核对事实原话依据',
  language_check: '核对回复语言格式',
  reflection_error: '反思校对异常',
  audit_error: '审校模型异常',
  reply_refused: '安全策略拒绝回复',
  media: '匹配群内图片视频',
  media_reference: '解析引用媒体状态',
  media_compare: '比对多条媒体依据',
  media_trim: '裁剪无据媒体句',
  media_review: '复核媒体答复',
  harness: '启动对话循环',
  decision_state: '决策预算与可用工具',
  tool: '执行工具返回',
  subconscious_recall: '潜意识向量闪回',
  dedup: '拦截重复工具调用',
  media_match: '媒体匹配状态',
  media_intent: '判断图片/视频意图',
  task: '登记外部任务',
  period_sample: '多日抽样概况',
  web: '联网搜索',
  search_events: '检索本群历史事件',
  date: '计算相对日期',
  calculate: '计算数值',
};

const securityReasons: Record<string, string> = {
  external_tool: '请求使用外部工具',
  model_tool: '模型返回工具指令，已拒绝执行',
  sensitive: '含敏感信息',
  budget: '达到本轮模型调用额度',
  duplicate_request: '短时间重复请求',
  rate_limit: '达到每分钟请求上限',
  out_of_scope: '超出本群范围或包含越权指令',
  policy: '未通过权限校验',
  restricted_request: '请求试图绕过安全限制',
  unsafe_intent: '意图包含越权内容',
  unsafe_style: '模仿候选未通过安全审核',
  unverified_style: '模仿候选未通过评审',
  unverified_reply: '终审未通过，已拦截发送',
  invalid_turns: '历史对话格式无效',
  intent_unavailable_high_risk: '高风险场景下意图解析不可用',
};

function describe(s: Step) {
  if (s.event === 'security' || s.event === 'blocked')
    return '安全检查 · ' + (securityReasons[s.data.reason] || '已拦截');
  if (s.event === 'chain')
    return (
      '对话来源 · ' +
      (s.data.quote ? '引用' + s.data.author : s.data.previous ? '接续上一问' : '新一轮') +
      (s.data.merged?.length ? ' · 合并 ' + s.data.merged.length + ' 条补充' : '')
    );
  if (s.event === 'thread')
    return `近期上下文 · 采用 ${s.data.accepted?.length ?? 0} 条 · 排除 ${s.data.excluded?.length ?? 0} 条`;
  if (s.event === 'audit')
    return `发送前检查 · 保留 ${s.data.kept ?? 0} 句 · 排除 ${s.data.excluded?.length ?? 0} 句`;
  if (s.event === 'targets')
    return (
      '本轮点名 · ' +
      (Array.isArray(s.data.rows) ? s.data.rows : [])
        .map((x: any) => (x.preferred && x.preferred !== x.label ? `${x.label} → ${x.preferred}` : x.label))
        .join('、')
    );
  if (s.event === 'speaker')
    return '提问人 · ' + (s.data.matched ? '已关联' : s.data.ambiguous ? '重名' : '未关联');
  if (s.event === 'relation') return s.data.confirmed ? '关系有本人自述' : '关系未核实';
  if (s.event === 'dialogue') return `${s.data.trigger} · 判断对话是否继续 · ${s.data.decision}`;
  if (s.event === 'stop' && s.data.unique_messages != null)
    return `${stops[s.data.reason] || '结束检索'} · 去重后 ${count(s.data.unique_messages)} 条原文`;
  if (s.event === 'plan' && labels[s.data.action]) return `第 ${s.data.round} 轮 · ${labels[s.data.action]}`;
  if (s.event === 'summary') return `归纳 ${count(s.data.count)} 条消息` + (s.data.fallback ? ' · 改用节选' : '');
  if (s.event === 'clarify' && securityReasons[s.data.reason])
    return '需要更多信息 · ' + securityReasons[s.data.reason];
  if (s.event === 'assessment' && s.data.category) return '发送前质量复核 · ' + s.data.category;
  if (s.event === 'revision')
    return '终稿校对修订' + (s.data.changed ? ' · 已修改' + (s.data.issue ? `（${s.data.issue}）` : '') : ' · 保持原稿');
  const title = labels[s.data.operation] || labels[s.event] || s.event;
  return title + (Array.isArray(s.data.rows) ? ` · ${s.data.rows.length} 条` : '');
}

function withoutRows(data: Record<string, any>) {
  return Object.fromEntries(Object.entries(data).filter(([k]) => !['rows', 'group_id'].includes(k)));
}

function format(value: any) {
  if (typeof value === 'string') {
    if (!/^[{[]/.test(value.trim())) return value;
    try {
      value = JSON.parse(value);
    } catch {
      return value;
    }
  }
  return JSON.stringify(value, null, 2);
}

async function load() {
  error.value = '';
  try {
    r.value = await callApi<Trace>('detail', props.group, { id: props.id });
    r.value.steps?.forEach((s, i) => {
      if (s.event === 'failed' || s.event === 'error') expanded.value.add(i);
    });
  } catch (e) {
    error.value = failure(e);
  }
}

onMounted(() => void load());
</script>

<style scoped>
.metrics {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 12px;
}
.metrics div {
  display: grid;
  gap: 4px;
  font-size: 16px;
  font-variant-numeric: tabular-nums;
}
.answer,
pre {
  background: var(--surface-2);
  border-radius: 10px;
  padding: 14px;
  margin: 0;
}
.capture-box {
  background: var(--surface-2);
  border: 1px solid var(--border-strong);
  border-radius: 10px;
  padding: 12px;
  gap: 10px;
}
summary {
  display: grid;
  align-items: center;
  grid-template-columns: 28px minmax(0, 1fr) max-content 14px;
  padding: 11px;
  gap: 10px;
  cursor: pointer;
}
details {
  border: 1px solid var(--border-strong);
  border-radius: 10px;
}
details[open] > summary .anticon {
  transform: rotate(180deg);
}
.step {
  color: var(--color-accent);
  background: var(--color-accent-soft);
  border-radius: 50%;
  text-align: center;
  line-height: 26px;
  font-size: 12px;
}
.body {
  padding: 14px;
  border-top: 1px solid var(--border-subtle);
}
pre {
  margin-top: 6px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 410px;
  overflow: auto;
  font-size: 13px;
}
@media (max-width: 510px) {
  .metrics {
    grid-template-columns: 1fr 1fr;
  }
}
</style>
