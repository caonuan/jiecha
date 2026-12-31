export type AppMeta = {
  assistant_name: string;
  tasks_enabled: boolean;
  video_enabled: boolean;
};

export type Room = {
  id: string;
  desktop_id?: string;
  title: string;
  members: number;
  messages: number;
  first: number | null;
  last: number | null;
};

export type Member = {
  person_id: number;
  name: string;
  identity: string;
  gender?: string;
  aliases: string[];
  messages: number;
  texts: number;
  first_at: number;
  last_at: number;
  version: number;
  saved: boolean;
  source: 'ai' | 'manual' | 'none';
};

export const fields = {
  name: '姓名',
  nicknames: '外号和称呼',
  gender: '性别',
  personality: '性格特点',
  background: '基本情况',
  interests: '兴趣和话题',
  style: '说话习惯',
} as const;

export type Field = keyof typeof fields;

export type MemberNote = {
  body: string;
  shared: boolean;
  version: number;
  updated_at: number | null;
  excluded: boolean;
};

export type Original = {
  id: number;
  timestamp: number;
  content: string;
  sender_name?: string;
  mention?: string;
  interaction?: 'before' | 'after' | 'reply' | 'answered';
  anchor?: number;
  context?: string;
  similarity?: number;
  points?: string[];
};

export type Profile = Member & {
  fields: Record<Field, string>;
  evidence: Record<Field, Original[]>;
  manual_nicknames: string;
  sample_days?: number;
  detailed?: Field[];
  ledger?: {
    字段: Field | 'event';
    内容: string;
    状态: string;
    主题: string;
    依据: number[];
    作者: string;
    对象: string;
    开始: number;
    结束: number | null;
  }[];
  claims?: { 内容: string; 依据: number[]; 最后发言时间: number }[];
  preview: boolean;
  fixed: Field[];
  mention_count: number;
  reply_count?: number;
  adjacent_count?: number;
  updated_at: number;
  sample_count: number;
  trace_id?: string;
};

export const kinds = {
  chat: '试聊',
  profile: '生成画像',
  desktop: '实时互动',
  search: '群记录搜索',
} as const;

export const statuses = {
  ok: '完成',
  blocked: '已拦截',
  failed: '失败',
  running: '进行中',
  interrupted: '中断',
} as const;

const deliveries = {
  sent: '已发送',
  skipped: '未回复',
  pending: '处理中',
  blocked: '发送拦截',
  expired: '已过期',
  cooldown: '冷却中',
  duplicate: '已去重',
  unknown: '未确认',
  failed: '处理失败',
} as const;

export type DeliveryState = keyof typeof deliveries;

export type Step = { event: string; ms: number; data: Record<string, any> };

export type Trace = {
  group_id: string;
  group_title?: string;
  sender?: string;
  trigger?: string;
  delivery?: DeliveryState;
  late_echo?: boolean;
  delivery_stamp?: number;
  sent_text?: string;
  id: string;
  question: string;
  answer?: string;
  thread: string;
  stamp: number;
  elapsed: number;
  model: string;
  input_tokens: number;
  output_tokens: number;
  hits: number;
  calls: number;
  status: keyof typeof statuses;
  kind: keyof typeof kinds;
  steps?: Step[];
};

export const deliveryLabel = (r: Trace) =>
  r.late_echo ? '延迟确认' : r.delivery ? deliveries[r.delivery] : '无回执';

export const time = (ts?: number | null, full = true) => {
  if (ts == null) return '—';
  return new Date(ts * 1000 + 28800000).toISOString().slice(0, full ? 19 : 10).replace('T', ' ');
};

export const latency = (ms?: number | null) =>
  ms == null ? '—' : ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;

export const count = (n?: number | null) => (n == null ? '—' : n.toLocaleString('zh-CN'));

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export const failure = (e: unknown): string => {
  if (e instanceof ApiError) return e.message;
  if (e instanceof DOMException && e.name === 'AbortError') return '请求超时，请稍后重试';
  if (e instanceof Error && e.message) return e.message;
  return '请求失败，请重试';
};

export type EvalMetrics = {
  total_triggers: number;
  replied: number;
  skipped: number;
  failed_or_blocked: number;
  one_call_rate: number;
  avg_calls: number;
  wall_p50_ms: number | null;
  wall_p90_ms: number | null;
  wall_max_ms: number | null;
  model_p50_ms: number | null;
  avg_chars: number;
  buzzkill_rate: number;
  grovel_rate: number;
  blank_line_rate: number;
  repetition_rate: number;
  engagement_checked: number;
  engagement_rate: number;
  positive_rate: number;
  friction_rate: number;
};

export type EvalKnowledge = {
  jargon_groups: number;
  jargon_terms: number;
  events_active: number;
  events_superseded: number;
  roster_groups: number;
  roster_members: number;
  avatars_ready: number;
  stickers_ready: number;
};

export type EvalTelemetry = {
  window_days: number;
  generated_at: string;
  metrics: EvalMetrics;
  knowledge: EvalKnowledge;
  live_failures_count: number;
  battles_count: number;
  dimensions: Record<string, string>;
};

export type EvalBattleSummary = {
  id: string;
  title: string;
  created_at: string;
  cases_count: number;
  voted: boolean;
  human_wins_b?: number;
  human_wins_a?: number;
  human_ties?: number;
  human_net_win_rate?: number;
  label_a?: string;
  label_b?: string;
};

export type EvalTurn = {
  sender: string;
  question: string;
  cited?: [string, string] | null;
  quote?: string;
  reply: string;
};

export type EvalContextMsg = {
  sender: string;
  time: string;
  content: string;
  is_bot?: boolean;
};

export type EvalBattleCard = {
  id: string;
  dimension: string;
  dimension_label: string;
  title: string;
  rubric: string;
  group_title?: string;
  happened_at?: string;
  context?: EvalContextMsg[];
  left_turns: EvalTurn[];
  right_turns: EvalTurn[];
  left_side?: 'A' | 'B';
  right_side?: 'A' | 'B';
  left_label?: string;
  right_label?: string;
  llm_winner?: 'A' | 'B' | 'TIE';
  llm_winner_label?: string;
  llm_consistent?: boolean;
  llm_reason?: string;
  human_choice?: 'A' | 'B' | 'TIE';
  human_choice_label?: string;
  human_pick?: 'L' | 'R' | 'TIE';
};

export type EvalRunSummary = {
  buzzkill_rate: number;
  grovel_rate: number;
  blank_line_rate: number;
  multi_turn_repeat_rate: number;
  avg_chars: number;
  p50_ms: number;
  p90_ms: number;
};

export type EvalHumanReport = {
  voted: number;
  wins_b: number;
  wins_a: number;
  ties: number;
  human_net_win_rate: number;
  human_llm_agreement: number;
  voted_at?: string;
};

export type EvalBattleDetail = {
  id: string;
  source?: string;
  title: string;
  created_at: string;
  cases_count: number;
  revealed: boolean;
  voted: boolean;
  cards: EvalBattleCard[];
  label_a?: string;
  label_b?: string;
  verdict?: string;
  wins_a?: number;
  wins_b?: number;
  ties?: number;
  net_win_rate?: number;
  consistency_rate?: number;
  summary_a?: EvalRunSummary;
  summary_b?: EvalRunSummary;
  human?: EvalHumanReport | null;
};

export type CapturedFailure = {
  id: string;
  title: string;
  rubric: string;
  dimension: string;
  dimension_label: string;
  question: string;
  bad_reply: string;
  expect_no_buzzkill: boolean;
  captured_at: string;
};

export const evalDimensions: Record<string, string> = {
  banter_wit: '起哄整活与接梗幽默',
  anti_yesman: '抗连怼脾气与防复读',
  social_subtext: '人物指代、立场与反串读空气',
  memory_flashback: '老梗闪回、群黑话与事件覆盖',
  visual_vibe: '头像/表情包画面理解与诚实边界',
  scene_switch: '闲聊与正经查档无缝切换',
};

export async function callApi<T>(
  action: string,
  group?: string,
  data: Record<string, unknown> = {},
  timeoutMs = 53000,
): Promise<T> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const body = group ? { ...data, group } : data;
    const res = await fetch('/api/' + encodeURIComponent(action), {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Jiecha-Web': '1',
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    const text = await res.text();
    let parsed: any = null;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = null;
      }
    }
    if (!res.ok) {
      const msg =
        parsed && typeof parsed.message === 'string' && parsed.message
          ? parsed.message
          : `请求失败 (${res.status})`;
      throw new ApiError(msg, res.status);
    }
    return parsed as T;
  } finally {
    window.clearTimeout(timer);
  }
}

export async function fetchOriginal(
  group: string,
  id: number | string,
  signal: AbortSignal,
  source = false,
): Promise<Blob> {
  const isTask = typeof id === 'string';
  const endpoint = isTask ? '/api/task_asset' : '/api/original';
  const payload = isTask ? (source ? { id, source } : { id }) : { group, id };
  const res = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Jiecha-Web': '1',
    },
    body: JSON.stringify(payload),
    signal,
  });
  if (!res.ok) {
    let msg = `原件加载失败 (${res.status})`;
    try {
      const data = await res.json();
      if (data && typeof data.message === 'string') msg = data.message;
    } catch {
      // ignore
    }
    throw new ApiError(msg, res.status);
  }
  return await res.blob();
}
