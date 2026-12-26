# shared-ui

Source-only shared package for the conversational agent chat UI. Contains types,
components, streaming engine, and state management consumed by three apps:

- **Main SPA** (`tessallite/frontend`) — full agent chat with trace drawer, judge UI, personas, feedback
- **Conversational client** (`conversational-client/frontend`) — standalone chat with model picker, embed mode
- **Excel plugin** (`tessallite/excel-plugin`) — full shared chat canvas with Excel-specific Insert Table/Chart/Pivot actions

## How it works

No build step or published output. Its `package.json` declares shared peers and
locked development dependencies for type-checking. Consumers resolve imports
via tsconfig path alias (`@tessallite/shared-ui/*` -> `shared-ui/src/*`) and
Vite `resolve.alias`. Each consumer's `node_modules` provides React, MUI,
Zustand, and other dependencies.

### Type-checking in a consumer

tsc follows the path alias into shared-ui source and must resolve its imports
(React, MUI, Zustand, ...) as well. Each consumer's `tsconfig.json` maps every
bare import to its own `node_modules`, type packages first:

```json
"*": ["./node_modules/@types/*", "./node_modules/*"]
```

So a consumer needs only its own `npm ci`: no link above shared-ui, no install
inside shared-ui, and every consumer type-checks shared-ui against the library
versions it ships. Vite does the same for bundling through `resolve.dedupe`.
The same holds in Docker builds.

## Package structure

```
src/
  index.ts                  # barrel export
  types/                    # adapter, turn, conversation, config, streaming
  providers/ChatProvider    # React context: adapter + t() + config + projectId
  stores/conversationStore  # Zustand store (active conv, streaming state)
  streaming/messagesStream  # SSE engine with retry, timeout, idempotency guard
  hooks/useAutoScroll       # auto-scroll with near-bottom detection
  utils/chartSpec           # auto-chart spec builder
  components/               # ChatCanvas, AssistantTurn and other chat controls
```

## Adapter pattern

Each consumer implements `AgentChatAdapter` to bridge its API transport layer
(axios+CSRF, fetch+Bearer, custom client) to the shared components. The adapter
returns a raw `Response` from `streamMessageRaw`; the shared SSE engine handles
parsing, retry, and timeout. Hosts load their own configuration and persona choices.
The web app and Excel pass feedback callbacks to the canvas. Standalone and
embedded chat offer neither feedback nor conversation export.

## Security

All rendered HTML passes through DOMPurify and renders inside a sandboxed iframe
(`sandbox="allow-same-origin"`, never `allow-scripts`). Consumers must not
render `rendered_output` via raw `dangerouslySetInnerHTML`.

## i18n

Zero i18n dependencies. Receives a `t(key, params?)` function via `ChatProvider`
context. Each consumer provides its own translation backend.
