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
  {
    rules: {
      // 排版交給 Prettier；eslint-config-prettier 沒涵蓋這條排版規則
      'vue/first-attribute-linebreak': 'off',
      // eslint-config-prettier 會關掉它，但它是邏輯檢查，和 Prettier 不衝突
      'no-unexpected-multiline': 'error',
    },
  },
);
// Your custom configs here
