// @ts-check
import withNuxt from './.nuxt/eslint.config.mjs';
import prettier from 'eslint-config-prettier/flat';

export default withNuxt(
  // E2E 的 build 與 Playwright 的輸出不是原始碼（見 .nuxtignore）
  {
    ignores: [
      '.nuxt-e2e/**',
      '.output-e2e/**',
      '.auth-e2e/**',
      'test-results/**',
      'e2e-logs/**',
      'playwright-report/**',
    ],
  },
  // 放在 Nuxt 設定之後，才蓋得掉 @nuxt/eslint 開的排版規則
  prettier,
  // eslint-config-prettier 沒有關這條，但它和 Prettier 的屬性換行互相衝突
  { rules: { 'vue/first-attribute-linebreak': 'off' } },
);
// Your custom configs here
