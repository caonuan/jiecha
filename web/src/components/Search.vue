<template>
  <section class="jc-card box stack search">
    <h2>查找群记录</h2>
    <a-input-search
      v-model:value="query"
      enter-button="搜索"
      :loading="busy"
      :maxlength="240"
      placeholder="输入关键词，或描述想找的那段对话"
      @search="search"
    />
    <div v-if="!trace" class="muted">
      从「{{ room.title }}」的 {{ count(room.messages) }} 条记录中查找，点击结果查看前后文。
    </div>
    <div v-else class="line">
      <small>「{{ term }}」· {{ rows.length }} 个相关片段，最多展示 12 个</small>
      <button class="link" @click="$emit('trace', trace)">查看检索过程</button>
    </div>
    <div v-if="trace && !rows.length" class="empty">没有找到相关消息，可以换个说法试试。</div>
    <div v-if="rows.length">
      <button v-for="r in rows" :key="r.id" class="origin" @click="$emit('context', r.id)">
        <div class="line">
          <b>{{ r.sender_name || '群成员' }}</b>
          <small>{{ time(r.timestamp) }}</small>
        </div>
        <div class="copy">{{ r.content }}</div>
        <span class="link">查看前后文 <RightOutlined /></span>
      </button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ref } from 'vue';
import { message } from 'ant-design-vue';
import { RightOutlined } from '@ant-design/icons-vue';
import { callApi, count, failure, time, type Original, type Room } from '@/api/jiecha';

const props = defineProps<{ room: Room }>();
defineEmits<{ context: [id: number]; trace: [id: string] }>();

const query = ref('');
const term = ref('');
const busy = ref(false);
const trace = ref('');
const rows = ref<Original[]>([]);

async function search() {
  if (busy.value || !query.value.trim()) return;
  term.value = query.value.trim();
  busy.value = true;
  trace.value = '';
  rows.value = [];
  try {
    const data = await callApi<{ rows: Original[]; trace_id: string }>('search', props.room.id, {
      query: term.value,
    });
    rows.value = data.rows;
    trace.value = data.trace_id;
  } catch (e) {
    message.error(failure(e));
  } finally {
    busy.value = false;
  }
}
</script>

<style scoped>
.search {
  max-width: 960px;
  margin: auto;
}
.copy {
  margin: 6px 0;
}
</style>
