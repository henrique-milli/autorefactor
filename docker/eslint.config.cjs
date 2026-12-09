module.exports = [{
  files: ["**/*.{js,jsx,ts,tsx,mjs,cjs}"],
  languageOptions: {
    parser: require("@typescript-eslint/parser"),
    parserOptions: { ecmaFeatures: { jsx: true } },
  },
  rules: {
    "no-duplicate-case": "error",
    "no-dupe-keys": "error",
    "no-unreachable": "error",
    "no-self-assign": "error",
    "no-constant-binary-expression": "error",
  },
}];
