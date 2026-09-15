/// <reference types="vitest" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

/**
 * Build and dev-server configuration.
 *
 * The dev proxy forwards the whole API prefix. Previously it forwarded only
 * `/api`, while authentication lived under `/auth` — so signing in locally
 * failed unless VITE_API_URL was set, which was not documented anywhere.
 */
export default defineConfig({
  plugins: [react()],
  server: {
    port: 8080,
    proxy: {
      '/api': {
        target: process.env.VITE_DEV_API_URL || 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: './src/__tests__/setup.js',
    // Only our own tests; node_modules contains packages that ship their own.
    include: ['src/**/*.test.{js,jsx}'],
  },
  build: {
    sourcemap: true,
    rollupOptions: {
      output: {
        // Split the dependencies that change rarely from application code, so
        // a deploy does not invalidate the whole cached bundle — and keep the
        // two heavy, single-screen libraries out of the initial download.
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
          charts: ['recharts'],
          telephony: ['@twilio/voice-sdk'],
          // Numbering-plan metadata: sizeable, needed on nearly every screen,
          // and effectively immutable. Its own chunk so an application deploy
          // does not invalidate it in the browser cache.
          phone: ['libphonenumber-js/min'],
        },
      },
    },
  },
});
