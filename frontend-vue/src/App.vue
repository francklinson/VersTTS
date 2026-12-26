<script setup lang="ts">
import { onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import ToastHost from '@/components/ToastHost.vue'
import AmbientBackground from '@/components/AmbientBackground.vue'

const route = useRoute()
const auth = useAuthStore()

onMounted(() => {
  if (auth.token) auth.fetchMe()
})
</script>

<template>
  <component :is="route.name === 'login' ? 'div' : 'div'" class="app-root">
    <AmbientBackground />
    <router-view v-slot="{ Component }">
      <transition name="route" mode="out-in">
        <component :is="Component" :key="route.path" />
      </transition>
    </router-view>
    <ToastHost />
  </component>
</template>

<style scoped>
.app-root {
  min-height: 100vh;
}
</style>
