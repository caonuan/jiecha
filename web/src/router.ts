import { createRouter, createWebHistory } from 'vue-router';
import WorkbenchView from '@/views/WorkbenchView.vue';
import RecordsView from '@/views/RecordsView.vue';
import TasksView from '@/views/TasksView.vue';

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'workbench', component: WorkbenchView },
    { path: '/records', name: 'records', component: RecordsView },
    { path: '/tasks', name: 'tasks', component: TasksView },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
});
