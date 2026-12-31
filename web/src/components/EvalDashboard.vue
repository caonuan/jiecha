<template>
  <div class="wx stack eval-page">
    <!-- 一、群聊体验体检 -->
    <section class="jc-card box stack">
      <div class="line">
        <div>
          <h2>群聊体验体检</h2>
          <small>自动统计助手最近在实时群互动中的速度、自然度和群友续聊反应，只看汇总数字，不输出聊天隐私。</small>
        </div>
        <div class="actions">
          <a-radio-group v-model:value="days" size="small" button-style="solid" @change="loadTelemetry">
            <a-radio-button :value="1">近1天</a-radio-button>
            <a-radio-button :value="3">近3天</a-radio-button>
            <a-radio-button :value="7">近7天</a-radio-button>
            <a-radio-button :value="30">近30天</a-radio-button>
          </a-radio-group>
          <a-button size="small" :loading="telLoading" @click="loadTelemetry">刷新</a-button>
        </div>
      </div>
      <a-alert v-if="telError" type="error" show-icon :message="telError" />
      <a-spin v-else-if="telLoading && !tel" />
      <template v-else-if="tel">
        <div class="kpi-grid">
          <div class="kpi-card">
            <small>回复速度（一半回复用时）</small>
            <div class="kpi-val">{{ fmtSec(tel.metrics.wall_p50_ms) }}</div>
            <small>最慢那批 {{ fmtSec(tel.metrics.wall_p90_ms) }} · 模型思考 {{ fmtSec(tel.metrics.model_p50_ms) }}</small>
          </div>
          <div class="kpi-card">
            <small>一轮直接答出</small>
            <div class="kpi-val" :class="rateGood(tel.metrics.one_call_rate, 0.8)">{{ pct(tel.metrics.one_call_rate) }}</div>
            <small>平均调模型 {{ tel.metrics.avg_calls }} 次 · 平均 {{ tel.metrics.avg_chars }} 字</small>
          </div>
          <div class="kpi-card">
            <small>扫兴推脱话占比</small>
            <div class="kpi-val" :class="rateLowGood(tel.metrics.buzzkill_rate, 0.05, 0.15)">
              {{ pct(tel.metrics.buzzkill_rate) }}
            </div>
            <small>说“没数据没法排”这类扫兴话，越低越好</small>
          </div>
          <div class="kpi-card">
            <small>滑跪道歉占比</small>
            <div class="kpi-val" :class="rateLowGood(tel.metrics.grovel_rate, 0.05, 0.12)">
              {{ pct(tel.metrics.grovel_rate) }}
            </div>
            <small>被群友一怼就认怂道歉，越低越好</small>
          </div>
          <div class="kpi-card">
            <small>空行模板占比</small>
            <div class="kpi-val" :class="rateLowGood(tel.metrics.blank_line_rate, 0.02, 0.08)">
              {{ pct(tel.metrics.blank_line_rate) }}
            </div>
            <small>两句话硬空一行像机器人，越低越好</small>
          </div>
          <div class="kpi-card">
            <small>连续复读率</small>
            <div class="kpi-val" :class="rateLowGood(tel.metrics.repetition_rate, 0.15, 0.3)">
              {{ pct(tel.metrics.repetition_rate) }}
            </div>
            <small>连续聊天时反复嚼同一个词，越低越好</small>
          </div>
          <div class="kpi-card">
            <small>群友接着聊</small>
            <div class="kpi-val" :class="rateGood(tel.metrics.engagement_rate, 0.55)">
              {{ pct(tel.metrics.engagement_rate) }}
            </div>
            <small>夸/笑 {{ pct(tel.metrics.positive_rate) }} · 负向反馈 {{ pct(tel.metrics.friction_rate) }}</small>
          </div>
          <div class="kpi-card">
            <small>有效发言数</small>
            <div class="kpi-val">{{ tel.metrics.replied }} 条</div>
            <small>
              共触发 {{ tel.metrics.total_triggers }} · 跳过 {{ tel.metrics.skipped }} · 失败/拦截
              {{ tel.metrics.failed_or_blocked }}
            </small>
          </div>
        </div>
        <div class="memory-bar">
          <span class="muted">已自动整理的群记忆：</span>
          <span class="tag">群黑话 {{ tel.knowledge.jargon_terms }} 条（{{ tel.knowledge.jargon_groups }} 个群）</span>
          <span class="tag">
            进行中动态 {{ tel.knowledge.events_active }} 条（自动覆盖过期 {{ tel.knowledge.events_superseded }} 条）
          </span>
          <span class="tag">群友印象卡 {{ tel.knowledge.roster_members }} 人</span>
          <span class="tag">已看懂头像 {{ tel.knowledge.avatars_ready }} 个</span>
          <span class="tag">已看懂表情包 {{ tel.knowledge.stickers_ready }} 个</span>
          <span class="tag">回归翻车题 {{ tel.live_failures_count }} 道</span>
        </div>
      </template>
    </section>

    <!-- 二、双盲投票对比 -->
    <section class="jc-card box stack">
      <div class="line">
        <div>
          <h2>双盲投票对比</h2>
          <small>随机打乱左右顺序、隐藏版本名字，凭平时聊天的感觉选哪边更自然，投完揭晓新版到底有没有变好。</small>
        </div>
        <div class="actions">
          <a-select
            v-if="battles.length"
            :value="selectedBattleId"
            class="battle-select"
            placeholder="选择一场对比"
            :options="battleOptions"
            @change="onSelectBattle"
          />
          <a-button size="small" :loading="battleLoading" @click="refreshBattles">刷新列表</a-button>
        </div>
      </div>

      <a-alert v-if="battleError" type="error" show-icon :message="battleError" />
      <a-spin v-else-if="battleLoading && !detail" />
      <div v-else-if="!battles.length" class="empty">
        还没有双盲对比记录。运行 <code>python3 -m jiecha.eval.social_arena battle</code> 并将产物放到
        <code>$JIECHA_HOME/eval-arena/&lt;对局名&gt;/</code> 后，这里即可直接盲投。
      </div>
      <template v-else-if="detail">
        <div v-if="!detail.revealed" class="guide-banner line">
          <div>
            <b>盲测进行中（已选 {{ pickedCount }} / {{ detail.cards.length }} 题）</b>
            <div class="muted">每一题的左右顺序都是随机打乱的，不用全选完也可以提交揭晓。</div>
          </div>
          <button class="link" @click="peekResult">不想投，直接看机器裁判结果</button>
        </div>

        <div v-else class="reveal-banner stack" :class="revealClass">
          <div class="line">
            <div>
              <h3 class="reveal-title">
                <template v-if="detail.human">
                  你的盲选：{{ detail.label_b }} 赢 {{ detail.human.wins_b }} 题 · {{ detail.label_a }} 赢
                  {{ detail.human.wins_a }} 题 · 差不多 {{ detail.human.ties }} 题（净胜率
                  {{ fmtSigned(detail.human.human_net_win_rate) }}%）
                </template>
                <template v-else>
                  机器双盲裁判：{{ detail.label_b }} 赢 {{ detail.wins_b }} 题 · {{ detail.label_a }} 赢
                  {{ detail.wins_a }} 题 · 平局 {{ detail.ties }} 题（净胜率 {{ fmtSigned(detail.net_win_rate ?? 0) }}%）
                </template>
              </h3>
              <small>
                <template v-if="detail.human">
                  机器双盲裁判：{{ detail.label_b }} 赢 {{ detail.wins_b }} / 输 {{ detail.wins_a }} / 平
                  {{ detail.ties }} · 你和机器裁判看法一致率 <b>{{ detail.human.human_llm_agreement }}%</b> ·
                  换位复核稳定度 {{ detail.consistency_rate }}%
                </template>
                <template v-else>
                  机器正反换位复核一致率 {{ detail.consistency_rate }}% · 你也可以点右侧按钮自己盲投一遍验证
                </template>
              </small>
            </div>
            <a-button size="small" @click="startReblind">重新盲投一遍</a-button>
          </div>

          <div v-if="detail.summary_a && detail.summary_b" class="diff-strip">
            <span><b>扫兴话：</b>{{ pct(detail.summary_a.buzzkill_rate) }} → {{ pct(detail.summary_b.buzzkill_rate) }}</span>
            <span><b>滑跪道歉：</b>{{ pct(detail.summary_a.grovel_rate) }} → {{ pct(detail.summary_b.grovel_rate) }}</span>
            <span><b>空行模板：</b>{{ pct(detail.summary_a.blank_line_rate) }} → {{ pct(detail.summary_b.blank_line_rate) }}</span>
            <span v-if="detail.source !== 'live_replay'">
              <b>多轮复读：</b>{{ pct(detail.summary_a.multi_turn_repeat_rate) }} →
              {{ pct(detail.summary_b.multi_turn_repeat_rate) }}
            </span>
            <span><b>平均字数：</b>{{ detail.summary_a.avg_chars }} → {{ detail.summary_b.avg_chars }} 字</span>
            <span><b>回复速度：</b>{{ fmtSec(detail.summary_a.p50_ms) }} → {{ fmtSec(detail.summary_b.p50_ms) }}</span>
          </div>
        </div>

        <div class="stack">
          <article v-for="(card, idx) in detail.cards" :key="card.id" class="case-card stack">
            <div class="line">
              <div class="actions">
                <b>第 {{ idx + 1 }} 题 · {{ card.title }}</b>
                <span class="tag" :class="{ ok: card.dimension === 'live_replay' }">{{ card.dimension_label }}</span>
              </div>
              <span v-if="!detail.revealed && picks[card.id]" class="tag ok">
                已选：{{ picks[card.id] === 'L' ? '左边' : picks[card.id] === 'R' ? '右边' : '差不多' }}
              </span>
            </div>
            <small v-if="card.rubric" class="muted">{{ card.rubric }}</small>

            <div v-if="card.context?.length" class="ctx-box stack">
              <small class="ctx-head">群里前情（前 {{ card.context.length }} 条上下文）</small>
              <div v-for="(m, mi) in card.context" :key="mi" class="ctx-line">
                <small class="ctx-time">{{ m.time }}</small>
                <b :class="{ 'ctx-bot': m.is_bot }">{{ m.sender }}：</b>
                <span class="copy">{{ m.content }}</span>
              </div>
            </div>

            <div class="compare-grid">
              <div
                class="pane"
                :class="{
                  picked: !detail.revealed && picks[card.id] === 'L',
                  winner: detail.revealed && card.llm_winner && card.llm_winner === card.left_side,
                }"
              >
                <div class="pane-head line">
                  <b>{{ detail.revealed ? '左边 · ' + card.left_label : '左边回复' }}</b>
                  <span v-if="detail.revealed && card.llm_winner === card.left_side" class="tag ok">机评更佳</span>
                </div>
                <div v-for="(t, ti) in card.left_turns" :key="ti" class="turn">
                  <div class="q-line">
                    <b>{{ t.sender }}：</b>
                    <span v-if="t.cited" class="cite">「引用 {{ t.cited[0] }}：{{ t.cited[1] }}」</span>
                    <span v-else-if="t.quote" class="cite">「引用助手旧答：{{ t.quote }}」</span>
                    {{ t.question }}
                  </div>
                  <div class="a-line copy">
                    <b>{{ botLabel }}：</b>{{ t.reply || '（未回复）' }}
                  </div>
                </div>
              </div>

              <div
                class="pane"
                :class="{
                  picked: !detail.revealed && picks[card.id] === 'R',
                  winner: detail.revealed && card.llm_winner && card.llm_winner === card.right_side,
                }"
              >
                <div class="pane-head line">
                  <b>{{ detail.revealed ? '右边 · ' + card.right_label : '右边回复' }}</b>
                  <span v-if="detail.revealed && card.llm_winner === card.right_side" class="tag ok">机评更佳</span>
                </div>
                <div v-for="(t, ti) in card.right_turns" :key="ti" class="turn">
                  <div class="q-line">
                    <b>{{ t.sender }}：</b>
                    <span v-if="t.cited" class="cite">「引用 {{ t.cited[0] }}：{{ t.cited[1] }}」</span>
                    <span v-else-if="t.quote" class="cite">「引用助手旧答：{{ t.quote }}」</span>
                    {{ t.question }}
                  </div>
                  <div class="a-line copy">
                    <b>{{ botLabel }}：</b>{{ t.reply || '（未回复）' }}
                  </div>
                </div>
              </div>
            </div>

            <div v-if="!detail.revealed" class="vote-bar">
              <button class="vote-btn" :class="{ active: picks[card.id] === 'L' }" @click="pick(card.id, 'L')">
                左边更像真朋友
              </button>
              <button class="vote-btn" :class="{ active: picks[card.id] === 'TIE' }" @click="pick(card.id, 'TIE')">
                差不多 / 平局
              </button>
              <button class="vote-btn" :class="{ active: picks[card.id] === 'R' }" @click="pick(card.id, 'R')">
                右边更像真朋友
              </button>
            </div>
            <div v-else class="judge-foot line">
              <span v-if="card.human_choice_label">
                你的选择：<b>{{ card.human_choice_label }}</b>
              </span>
              <span class="muted">
                机器双盲点评：<b>{{ card.llm_winner_label }}</b>
                <template v-if="card.llm_reason">（{{ card.llm_reason }}）</template>
              </span>
            </div>
          </article>
        </div>

        <div v-if="!detail.revealed" class="submit-bar line">
          <span>
            已选择 <b>{{ pickedCount }}</b> / {{ detail.cards.length }} 题
          </span>
          <a-button type="primary" size="large" :disabled="pickedCount === 0" :loading="submitting" @click="submitVotes">
            提交投票并揭晓真相
          </a-button>
        </div>
      </template>
    </section>

    <!-- 三、已收录的回归翻车题 -->
    <section class="jc-card box stack">
      <div class="line">
        <div>
          <h2>已收录的回归翻车题（{{ failures.length }} 道）</h2>
          <small>
            在「AI 调用跟踪」里点开任何一条回得不好的试聊或互动记录，点「脱敏收进回归题库」即可一键收录到这里。
          </small>
        </div>
        <a-button size="small" :loading="failLoading" @click="loadFailures">刷新</a-button>
      </div>
      <div v-if="!failures.length" class="empty">
        还没有收录过回归翻车题。去「AI 调用跟踪」里点开任意一条对话记录即可随时收录。
      </div>
      <div v-else class="stack">
        <div v-for="item in failures" :key="item.id" class="fail-row stack">
          <div class="line">
            <div class="actions">
              <b>{{ item.title }}</b>
              <span class="tag">{{ item.dimension_label }}</span>
              <small>{{ item.id }} · {{ item.captured_at.slice(0, 16).replace('T', ' ') }}</small>
            </div>
            <a-popconfirm
              title="确定从回归题库里移除这道题吗？"
              ok-text="移除"
              cancel-text="取消"
              @confirm="removeFailure(item.id)"
            >
              <button class="link danger">移除</button>
            </a-popconfirm>
          </div>
          <div class="copy"><b>脱敏原话：</b>{{ item.question }}</div>
          <div v-if="item.bad_reply" class="copy muted"><b>当时翻车回复：</b>{{ item.bad_reply }}</div>
          <div class="copy"><b>期望以后：</b>{{ item.rubric }}</div>
        </div>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { message } from 'ant-design-vue';
import {
  callApi,
  failure,
  type CapturedFailure,
  type EvalBattleDetail,
  type EvalBattleSummary,
  type EvalTelemetry,
} from '@/api/jiecha';

const props = defineProps<{ assistantName?: string }>();
const botLabel = computed(() => props.assistantName || '接茬');

const days = ref<1 | 3 | 7 | 30>(3);
const tel = ref<EvalTelemetry>();
const telLoading = ref(false);
const telError = ref('');

const battles = ref<EvalBattleSummary[]>([]);
const selectedBattleId = ref('');
const detail = ref<EvalBattleDetail>();
const battleLoading = ref(false);
const battleError = ref('');
const picks = ref<Record<string, 'L' | 'R' | 'TIE'>>({});
const submitting = ref(false);

const failures = ref<CapturedFailure[]>([]);
const failLoading = ref(false);

const battleOptions = computed(() =>
  battles.value.map((b) => ({
    value: b.id,
    label: `${b.title}（${b.cases_count}题 · ${b.voted ? '已投' : '待盲测'} · ${b.created_at.slice(5, 16).replace('T', ' ')}）`,
  })),
);

const pickedCount = computed(() => Object.keys(picks.value).length);

const revealClass = computed(() => {
  if (!detail.value) return '';
  const net = detail.value.human ? detail.value.human.human_net_win_rate : (detail.value.net_win_rate ?? 0);
  if (net >= 15) return 'good';
  if (net <= -15) return 'bad';
  return 'neutral';
});

function pct(v?: number) {
  if (v == null || Number.isNaN(v)) return '—';
  return `${(v * 100).toFixed(1)}%`;
}

function fmtSec(ms?: number | null) {
  if (ms == null || Number.isNaN(ms)) return '—';
  return ms < 1000 ? `${Math.round(ms)} 毫秒` : `${(ms / 1000).toFixed(1)} 秒`;
}

function fmtSigned(v: number) {
  return `${v >= 0 ? '+' : ''}${v.toFixed(1)}`;
}

function rateGood(v: number, goodMin: number) {
  if (v >= goodMin) return 'val-good';
  return '';
}

function rateLowGood(v: number, goodMax: number, badMin: number) {
  if (v <= goodMax) return 'val-good';
  if (v >= badMin) return 'val-bad';
  return 'val-warn';
}

let telSeq = 0;
let battleSeq = 0;

async function loadTelemetry() {
  const seq = ++telSeq;
  telLoading.value = true;
  telError.value = '';
  try {
    const res = await callApi<EvalTelemetry>('eval_telemetry', undefined, { days: days.value });
    if (seq === telSeq) tel.value = res;
  } catch (e) {
    if (seq === telSeq) telError.value = failure(e);
  } finally {
    if (seq === telSeq) telLoading.value = false;
  }
}

async function loadBattle(id: string, opts: { reveal?: boolean; reblind?: boolean } = {}) {
  if (!id) return;
  const seq = ++battleSeq;
  battleLoading.value = true;
  battleError.value = '';
  try {
    const res = await callApi<EvalBattleDetail>('eval_battle_detail', undefined, { id, ...opts });
    if (seq !== battleSeq) return;
    detail.value = res;
    if (!detail.value.revealed) {
      picks.value = {};
    }
  } catch (e) {
    if (seq === battleSeq) battleError.value = failure(e);
  } finally {
    if (seq === battleSeq) battleLoading.value = false;
  }
}

async function refreshBattles() {
  battleLoading.value = true;
  battleError.value = '';
  try {
    const res = await callApi<{ battles: EvalBattleSummary[] }>('eval_battles');
    battles.value = res.battles;
    if (!selectedBattleId.value || !battles.value.some((b) => b.id === selectedBattleId.value)) {
      selectedBattleId.value = battles.value[0]?.id || '';
    }
    if (selectedBattleId.value) {
      await loadBattle(selectedBattleId.value);
    } else {
      detail.value = undefined;
    }
  } catch (e) {
    battleError.value = failure(e);
  } finally {
    battleLoading.value = false;
  }
}

function onSelectBattle(id: string) {
  selectedBattleId.value = id;
  picks.value = {};
  void loadBattle(id);
}

function pick(cardId: string, side: 'L' | 'R' | 'TIE') {
  picks.value = { ...picks.value, [cardId]: side };
}

async function submitVotes() {
  if (!detail.value || pickedCount.value === 0) return;
  submitting.value = true;
  try {
    detail.value = await callApi<EvalBattleDetail>('eval_battle_vote', undefined, {
      id: detail.value.id,
      votes: picks.value,
    });
    message.success('投票已保存，真相已揭晓');
  } catch (e) {
    message.error(failure(e));
    submitting.value = false;
    return;
  }
  try {
    const listRes = await callApi<{ battles: EvalBattleSummary[] }>('eval_battles');
    battles.value = listRes.battles;
  } catch {
    // 列表刷新失败不覆盖成功提示
  } finally {
    submitting.value = false;
  }
}

function peekResult() {
  if (detail.value) void loadBattle(detail.value.id, { reveal: true });
}

function startReblind() {
  if (detail.value) {
    picks.value = {};
    void loadBattle(detail.value.id, { reblind: true });
  }
}

async function loadFailures() {
  failLoading.value = true;
  try {
    const res = await callApi<{ items: CapturedFailure[] }>('eval_failures');
    failures.value = res.items;
  } catch (e) {
    message.error(failure(e));
  } finally {
    failLoading.value = false;
  }
}

async function removeFailure(id: string) {
  try {
    await callApi('eval_failure_delete', undefined, { id });
    failures.value = failures.value.filter((x) => x.id !== id);
    if (tel.value) tel.value.live_failures_count = failures.value.length;
    message.success('已从回归题库移除');
  } catch (e) {
    message.error(failure(e));
  }
}

onMounted(() => {
  void loadTelemetry();
  void refreshBattles();
  void loadFailures();
});
</script>

<style scoped>
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.kpi-card {
  background: var(--surface-2);
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 13px 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.kpi-val {
  font-size: 22px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.25;
}
.val-good {
  color: var(--color-success);
}
.val-warn {
  color: var(--color-warn);
}
.val-bad {
  color: var(--color-down);
}
.memory-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-top: 4px;
}
.battle-select {
  width: min(360px, 76vw);
}
.guide-banner,
.reveal-banner {
  border-radius: 10px;
  padding: 14px 16px;
  border: 1px solid var(--border-strong);
  background: var(--surface-2);
}
.reveal-banner.good {
  background: rgba(16, 185, 129, 0.08);
  border-color: rgba(16, 185, 129, 0.35);
}
.reveal-banner.bad {
  background: rgba(239, 68, 68, 0.08);
  border-color: rgba(239, 68, 68, 0.35);
}
.reveal-title {
  margin: 0 0 4px;
  font-size: 16px;
  font-weight: 600;
}
.diff-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 12px 18px;
  font-size: 13px;
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
}
.case-card {
  border: 1px solid var(--border-strong);
  border-radius: 12px;
  padding: 15px;
  background: var(--surface-1);
}
.ctx-box {
  background: var(--surface-subtle);
  border: 1px dashed var(--border-strong);
  border-radius: 10px;
  padding: 10px 12px;
  gap: 5px;
}
.ctx-head {
  font-weight: 600;
  color: var(--text-secondary);
}
.ctx-line {
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-primary);
}
.ctx-time {
  margin-right: 6px;
  font-variant-numeric: tabular-nums;
}
.ctx-bot {
  color: var(--color-accent);
}
.compare-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}
.pane {
  background: var(--surface-2);
  border: 1.5px solid var(--border-subtle);
  border-radius: 10px;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}
.pane.picked {
  border-color: var(--color-accent);
}
.pane.winner {
  border-color: rgba(16, 185, 129, 0.55);
}
.pane-head {
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border-subtle);
  font-size: 13px;
}
.turn {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 13px;
}
.q-line {
  color: var(--text-secondary);
  line-height: 1.55;
}
.cite {
  font-size: 12px;
  opacity: 0.85;
  margin-right: 4px;
}
.a-line {
  background: var(--surface-subtle);
  border-radius: 8px;
  padding: 8px 10px;
  line-height: 1.65;
}
.vote-bar {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 10px;
}
.vote-btn {
  padding: 9px 12px;
  border-radius: 8px;
  border: 1px solid var(--border-strong);
  background: var(--surface-2);
  color: var(--text-primary);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s ease;
}
.vote-btn:hover {
  border-color: var(--color-accent);
  color: var(--color-accent);
}
.vote-btn.active {
  background: var(--color-accent);
  border-color: var(--color-accent);
  color: #fff;
}
.judge-foot {
  padding-top: 4px;
  font-size: 13px;
}
.submit-bar {
  position: sticky;
  bottom: 10px;
  z-index: 4;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-strong);
  background: var(--surface-1);
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.08);
}
.fail-row {
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 12px 14px;
  background: var(--surface-2);
  gap: 6px;
}
.danger {
  color: var(--color-down);
}
@media (max-width: 960px) {
  .kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 720px) {
  .compare-grid {
    grid-template-columns: 1fr;
  }
  .vote-bar {
    grid-template-columns: 1fr;
  }
}
</style>
