<script setup lang="ts">
// Shown on a mirror of the library in place of a form that would make or change
// an account: request access, set a password, forgot password, reset password.
// Those are done on the main site; the link leads to the same page there, with
// whatever the address carried (a token from a mailed link).
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { onMainSite, mainSiteName } from '../mirror'

const { t } = useI18n({ useScope: 'global' })
const route = useRoute()
const href = computed(() => onMainSite(route.fullPath))
</script>

<template>
  <div class="max-w-md mx-auto mt-10 bg-white dark:bg-gray-800 p-8 border border-gray-200 dark:border-gray-700 rounded-lg shadow-sm text-center">
    <h2 class="text-2xl font-bold mb-4 text-gray-900 dark:text-white">{{ t('mirror.accountTitle') }}</h2>
    <p class="text-sm text-gray-700 dark:text-gray-300 mb-6">{{ t('mirror.accountBody') }}</p>
    <a :href="href" class="inline-block w-full bg-blue-600 text-white py-2 px-4 rounded-md hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2">
      {{ t('mirror.accountGo', { main: mainSiteName() }) }}
    </a>
    <div class="mt-6 text-sm">
      <router-link :to="{ name: 'login' }" class="text-blue-600 dark:text-blue-400 hover:underline">{{ t('mirror.backToSignIn') }}</router-link>
    </div>
  </div>
</template>
