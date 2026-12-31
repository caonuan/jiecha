<template>
  <div class="page-container" :class="{ compact }">
    <div v-if="(title || $slots.extra || $slots.titleExtra) && !hideHeader" class="page-header">
      <div class="page-title-block">
        <div class="page-title-row">
          <h1 v-if="title" class="page-title">{{ title }}</h1>
          <slot name="titleExtra" />
        </div>
        <p v-if="description" class="page-desc">{{ description }}</p>
      </div>
      <div v-if="$slots.extra" class="page-extra">
        <slot name="extra" />
      </div>
    </div>
    <slot />
  </div>
</template>

<script setup lang="ts">
defineProps<{
  title?: string;
  description?: string;
  compact?: boolean;
  hideHeader?: boolean;
}>();
</script>

<style scoped>
.page-container {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.page-container.compact {
  gap: 10px;
}
.page-header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 10px 16px;
}
.page-title-block {
  min-width: 0;
}
.page-title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.page-title {
  margin: 0;
  font-size: 22px;
  line-height: 28px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--text-primary);
}
.compact .page-title {
  font-size: 18px;
  line-height: 24px;
}
.page-desc {
  margin: 4px 0 0;
  font-size: 13px;
  line-height: 20px;
  color: var(--text-secondary);
}
.page-extra {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
</style>
