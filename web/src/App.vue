<template>
  <a-config-provider :locale="zhCN" :theme="antdTheme">
    <div class="shell">
      <header class="topbar">
        <div class="topbar-inner">
          <router-link to="/" class="brand">
            <span class="brand-mark"><MessageOutlined /></span>
            <span class="brand-name">{{ meta.assistant_name || '接茬' }}</span>
            <span class="brand-badge">本地运行</span>
          </router-link>
          <nav class="main-nav" aria-label="主导航">
            <router-link to="/" class="nav-link" :class="{ active: route.path === '/' }">
              <AppstoreOutlined /> 工作台
            </router-link>
            <router-link to="/records" class="nav-link" :class="{ active: route.path === '/records' }">
              <ReadOutlined /> 聊天记录
            </router-link>
            <router-link to="/tasks" class="nav-link" :class="{ active: route.path === '/tasks' }">
              <CarryOutOutlined /> 任务队列
            </router-link>
          </nav>
          <div class="topbar-right">
            <a-button size="small" @click="toggleTheme">
              {{ dark ? '浅色主题' : '深色主题' }}
            </a-button>
          </div>
        </div>
      </header>
      <main class="viewport">
        <router-view />
      </main>
    </div>
  </a-config-provider>
</template>

<script setup lang="ts">
import { computed, onMounted, provide, reactive, ref, watchEffect } from 'vue';
import { useRoute } from 'vue-router';
import { theme } from 'ant-design-vue';
import zhCN from 'ant-design-vue/es/locale/zh_CN';
import { AppstoreOutlined, CarryOutOutlined, MessageOutlined, ReadOutlined } from '@ant-design/icons-vue';
import { callApi, type AppMeta } from '@/api/jiecha';

const route = useRoute();
const storedTheme = localStorage.getItem('jiecha-theme');
const dark = ref(
  storedTheme
    ? storedTheme === 'dark'
    : window.matchMedia?.('(prefers-color-scheme: dark)').matches ?? false,
);

const meta = reactive<AppMeta>({
  assistant_name: '接茬',
  tasks_enabled: false,
  video_enabled: false,
});
provide('appMeta', meta);

watchEffect(() => {
  document.documentElement.setAttribute('data-theme', dark.value ? 'dark' : 'light');
  localStorage.setItem('jiecha-theme', dark.value ? 'dark' : 'light');
});

const antdTheme = computed(() => ({
  algorithm: dark.value ? theme.darkAlgorithm : theme.defaultAlgorithm,
  token: {
    colorPrimary: dark.value ? '#6366f1' : '#4f46e5',
    borderRadius: 8,
  },
}));

function toggleTheme() {
  dark.value = !dark.value;
}

onMounted(async () => {
  try {
    const info = await callApi<AppMeta>('meta');
    meta.assistant_name = info.assistant_name || '接茬';
    meta.tasks_enabled = Boolean(info.tasks_enabled);
    meta.video_enabled = Boolean(info.video_enabled);
    document.title = `${meta.assistant_name} · 本地群聊工作台`;
  } catch {
    // 后端未就绪时保持默认展示
  }
});
</script>

<style scoped>
.shell {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 20;
  background: var(--surface-glass);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--border-subtle);
}
.topbar-inner {
  max-width: 1360px;
  margin: 0 auto;
  padding: 10px 20px;
  display: flex;
  align-items: center;
  gap: 20px;
  flex-wrap: wrap;
}
.brand {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  color: var(--text-primary);
  font-weight: 650;
  font-size: 16px;
}
.brand-mark {
  width: 30px;
  height: 30px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  color: #fff;
  background: var(--color-accent);
  font-size: 15px;
}
.brand-badge {
  font-size: 11px;
  font-weight: 500;
  color: var(--color-success);
  background: rgba(16, 185, 129, 0.12);
  padding: 2px 7px;
  border-radius: 999px;
}
.main-nav {
  display: flex;
  align-items: center;
  gap: 6px;
}
.nav-link {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 8px;
  font-size: 14px;
  color: var(--text-secondary);
  transition: background-color 0.15s ease, color 0.15s ease;
}
.nav-link:hover {
  background: var(--surface-hover);
  color: var(--text-primary);
}
.nav-link.active {
  background: var(--color-accent-soft);
  color: var(--color-accent);
  font-weight: 600;
}
.topbar-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
}
.viewport {
  width: 100%;
  max-width: 1360px;
  margin: 0 auto;
  padding: 20px;
  flex: 1;
}
@media (max-width: 640px) {
  .topbar-inner {
    padding: 8px 12px;
    gap: 10px;
  }
  .brand-badge {
    display: none;
  }
  .viewport {
    padding: 12px;
  }
  .nav-link {
    padding: 5px 9px;
    font-size: 13px;
  }
}
</style>
