import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'

// Standalone on purpose: vite.config.ts carries the PWA plugin, and a `test` block
// there would also enter vue-tsc's type-check inputs.
export default defineConfig({
  plugins: [vue()],
  test: {
    environment: 'happy-dom',
    include: ['src/**/*.test.ts']
  }
})
