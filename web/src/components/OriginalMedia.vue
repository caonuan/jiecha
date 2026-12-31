<template>
  <div ref="container" class="file">
    <template v-if="url">
      <a-image v-if="image" :src="url" alt="查看原图" @error="unsupported = true" />
      <video v-else controls playsinline :src="url" @error="unsupported = true" />
      <div class="links">
        <a :href="url" :download="'jiecha-' + id + '.' + extension">保存原件</a>
        <span v-if="unsupported">浏览器无法预览，请保存后打开</span>
        <button v-else-if="!image" @click="close">收起视频</button>
      </div>
    </template>
    <a-spin v-else-if="busy" size="small" />
    <a-button v-else size="small" @click="load">
      <template v-if="failed">加载失败，重试</template>
      <template v-else-if="image"><PictureOutlined /> 查看原图</template>
      <template v-else><PlayCircleOutlined /> 加载视频</template>
    </a-button>
    <span v-if="busy">{{ progress }}</span>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue';
import { PictureOutlined, PlayCircleOutlined } from '@ant-design/icons-vue';
import { fetchOriginal } from '@/api/jiecha';

const props = defineProps<{
  group: string;
  id: number | string;
  image: boolean;
  size?: number;
  source?: boolean;
}>();

const url = ref('');
const extension = ref('');
const container = ref<HTMLDivElement>();
const busy = ref(false);
const failed = ref(false);
const unsupported = ref(false);
const progress = props.image ? '正在加载图片' : '正在加载视频';
let observer: IntersectionObserver | undefined;
let controller: AbortController | undefined;

function close() {
  controller?.abort();
  if (url.value) URL.revokeObjectURL(url.value);
  url.value = '';
}

async function load() {
  if (busy.value || url.value) return;
  observer?.disconnect();
  busy.value = true;
  failed.value = false;
  unsupported.value = false;
  const request = new AbortController();
  controller = request;
  try {
    const file = await fetchOriginal(props.group, props.id, request.signal, props.source);
    if (request.signal.aborted) return;
    const extMap: Record<string, string> = {
      'image/jpeg': 'jpg',
      'image/png': 'png',
      'image/webp': 'webp',
      'video/mp4': 'mp4',
      'video/quicktime': 'mov',
    };
    const ext = extMap[file.type];
    if (!ext || (props.size != null && file.size !== props.size) || props.image !== file.type.startsWith('image/')) {
      throw new Error('invalid_media');
    }
    extension.value = ext;
    url.value = URL.createObjectURL(file);
  } catch {
    failed.value = true;
  } finally {
    busy.value = false;
  }
}

onMounted(() => {
  if (!props.image || (props.size ?? 0) > 4 * 1024 * 1024 || !window.IntersectionObserver || !container.value) return;
  observer = new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting)) void load();
  });
  observer.observe(container.value);
});

onBeforeUnmount(() => {
  observer?.disconnect();
  close();
});
</script>

<style scoped>
.file {
  margin: 10px 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.file :deep(.ant-image-img) {
  width: auto;
  max-width: min(100%, 360px);
  max-height: 240px;
  border-radius: 8px;
}
.file :deep(.ant-image) {
  max-width: 100%;
}
video {
  width: min(100%, 480px);
  max-height: 52vh;
  background: #111;
  border-radius: 8px;
}
.links {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 6px;
}
.links button,
.links a {
  color: var(--color-accent);
}
.file :deep(.ant-spin) {
  margin-right: 6px;
}
</style>
