import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      globals: globals.browser,
    },
    rules: {
      // Dates follow the language the person chose, not the browser's: one
      // function writes them (src/lib/formatDate.ts). `Intl.DateTimeFormat()`
      // stays allowed for reading the browser's time zone.
      'no-restricted-properties': [
        'error',
        ...['toLocaleString', 'toLocaleDateString', 'toLocaleTimeString'].map((property) => ({
          property,
          message: 'Write dates with src/lib/tz.ts or src/lib/formatDate.ts.',
        })),
      ],
      'no-restricted-syntax': [
        'error',
        {
          selector:
            "MemberExpression[property.name=/^format/] > :matches(CallExpression, NewExpression)[callee.object.name='Intl'][callee.property.name='DateTimeFormat']",
          message: 'Write dates with src/lib/tz.ts or src/lib/formatDate.ts.',
        },
        {
          selector: "NewExpression[callee.object.name='Intl'][callee.property.name='DateTimeFormat']",
          message: 'Write dates with src/lib/tz.ts or src/lib/formatDate.ts.',
        },
        // A window made by hand forgets some of what makes it one: of five
        // found, two did not close on Escape and three lost the key pressed
        // as they appeared (task f1b33203).
        {
          selector: "JSXAttribute[name.name='className'] Literal[value=/modal__backdrop/]",
          message: 'Use ModalShell: it closes on Escape, holds the focus and stacks.',
        },
      ],
    },
  },
])
