# Browser regression

This opt-in test starts an isolated FastAPI backend, Vite server and headless Chrome using a temporary SQLite database and disposable music files. It requires Linux, Chrome, Node, `/usr/share/nodejs/ws`, the project's installed Python dependencies and `music-ui/node_modules`. Both servers bind only to loopback. It skips unless `PEDRO_RUN_BROWSER_TEST=1` is set. The environment must permit loopback sockets.

```sh
PEDRO_RUN_BROWSER_TEST=1 python -m pytest -q -p no:cacheprovider tests/browser
```

The test checks that application Fetch/XHR requests use the configured test backend; preview and approval behavior; physical export and preserved originals; marking, quarantine and typed permanent deletion; and visible result counts. All test files are generated under pytest's temporary directory.
