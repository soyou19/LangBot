# Debug 公安监管智能体 Frontend

Please refer to the [Development Guide](https://langbot.app/docs/en/develop/dev-config) for more information.

## Tests

Run the frontend smoke tests without a backend process:

```bash
pnpm test:e2e
```

The Playwright suite starts Vite and mocks the 公安监管智能体 backend and Space APIs.
