<script setup lang="ts">
import { useToastStore } from '@/stores/toast'

const toast = useToastStore()
</script>

<template>
  <transition-group name="toast" tag="div" class="toast-host">
    <div v-for="t in toast.toasts" :key="t.id" class="toast" :class="{ error: t.isError }">
      {{ t.message }}
    </div>
  </transition-group>
</template>

<style scoped>
.toast-host {
  position: fixed;
  top: 20px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 9999;
  display: flex;
  flex-direction: column;
  gap: 8px;
  align-items: center;
  pointer-events: none;
}

.toast {
  padding: 12px 24px;
  border-radius: 10px;
  font-size: 14px;
  font-weight: 500;
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.35);
  background: var(--toast-bg);
  backdrop-filter: blur(10px);
  color: var(--ok);
  border: 1px solid rgba(52, 211, 153, 0.4);
  max-width: 80vw;
  word-break: break-word;
}

.toast.error {
  background: var(--toast-err-bg);
  color: var(--err);
  border-color: rgba(248, 113, 113, 0.4);
}

.toast-enter-active,
.toast-leave-active {
  transition: all 0.3s ease;
}

.toast-enter-from,
.toast-leave-to {
  opacity: 0;
  transform: translateY(-10px);
}
</style>
