import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'
import path from 'path'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [
    vue(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.ico', 'icon-192.png', 'icon-512.png', 'icon-512-maskable.png', 'botex-logo.svg'],
      manifest: {
        id: '/',
        name: 'BoteX Control',
        short_name: 'BoteX',
        description: 'Progressive Web App Command Center for BoteX Cloud & Harness',
        theme_color: '#0f172a',
        background_color: '#0f172a',
        display: 'standalone',
        display_override: ['window-controls-overlay', 'standalone'],
        categories: ['developer', 'utilities', 'productivity'],
        orientation: 'any',
        start_url: '/',
        scope: '/',
        // @ts-ignore
        version: '2.3.0',
        icons: [
          {
            src: '/icon-192.png',
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: '/icon-512.png',
            sizes: '512x512',
            type: 'image/png'
          },
          {
            src: '/icon-512-maskable.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable'
          }
        ]
      },
      workbox: {
        globPatterns: ['**/*.{js,css,html,woff2}'],
        globIgnores: ['**/SigmaViewport-*.js'],
        runtimeCaching: [
          {
            urlPattern: ({ sameOrigin, url }) =>
              sameOrigin && /\/assets\/SigmaViewport-[\w-]+\.js$/.test(url.pathname),
            handler: 'CacheFirst',
            options: {
              cacheName: 'memory-graph-assets',
              expiration: {
                maxEntries: 4,
                maxAgeSeconds: 30 * 24 * 60 * 60
              },
              cacheableResponse: {
                statuses: [0, 200]
              }
            }
          }
        ],
        cleanupOutdatedCaches: true,
        clientsClaim: true,
        skipWaiting: true,
        navigateFallbackDenylist: [/^\/api\//, /^\/mcp/, /^\/gate(?:\/|$)/]
      }
    })
  ],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          const nid = id.replace(/\\/g, '/')
          if (nid.includes('node_modules')) {
            if (nid.includes('/vue/') || nid.includes('/@vue/') || nid.includes('/pinia/')) {
              return 'vendor-vue'
            }
            if (nid.includes('/lucide-vue-next/')) {
              return 'vendor-icons'
            }
            if (nid.includes('/marked/')) {
              return 'vendor-marked'
            }
          }
        }
      }
    }
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src')
    }
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        ws: true
      },
      '/mcp': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true
      }
    }
  }
})
