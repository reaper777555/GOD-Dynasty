/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_MARKET_TOOLS?: string;
  readonly VITE_MARKET_SERVER?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
