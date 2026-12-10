import { defineConfig } from 'vitest/config'

// Standalone on purpose: vite.config.ts carries the PWA plugin, and a `test` block
// there would also enter vue-tsc's type-check inputs.
export default defineConfig({
  test: {
    environment: 'happy-dom',
    include: ['src/**/*.test.ts']
  }
})
