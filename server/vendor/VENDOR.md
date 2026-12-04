# Bundled third-party files (so the server works without internet)

| file | from | version | licence |
|---|---|---|---|
| `xterm.js`, `xterm.css` | npm `@xterm/xterm` (https://github.com/xtermjs/xterm.js) | 5.5.0 | MIT (`xterm.LICENSE`) |
| `addon-fit.js` | npm `@xterm/addon-fit` | 0.10.0 | MIT |

They are used by the Admin Panel's Terminal tab, unchanged, as published on npm. The SHA-256 of each file is pinned in
`tests/test_terminal.py`, so a changed file fails the tests.
