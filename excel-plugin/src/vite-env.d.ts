/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_GATEWAY_XMLA_PUBLIC_URL?: string;
  readonly VITE_GATEWAY_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
