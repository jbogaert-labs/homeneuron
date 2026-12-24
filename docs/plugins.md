# Writing a plugin

*[Nederlands](plugins.nl.md)*

A plugin is a Python class plus a small ES module for the UI.

```python
# plugin.py
from fastapi import APIRouter, Depends
from lokaleai.context import Context, User, ctx, current_user
from lokaleai.plugins import Plugin


class Hello(Plugin):
    id = "hello"  # [a-z][a-z0-9_-]{1,31}
    version = "1.0.0"
    name = {"en": "Hello", "nl": "Hallo"}
    description = {"en": "Example", "nl": "Voorbeeld"}
    interval = 60  # optional collector, seconds
    settings_schema = [  # rendered under Admin > Plugins
        {"key": "greeting", "type": "text", "default": "hi", "label": {"en": "Greeting", "nl": "Groet"}},
    ]
    i18n = {"en": {"title": "Hello"}, "nl": {"title": "Hallo"}}

    async def collect(self, c: Context):
        c.db.add_samples([("hello.value", 1.0)])

    def router(self):
        r = APIRouter()

        @r.get("/data")  # served at /api/p/hello/data
        def data(_: User = Depends(current_user), c: Context = Depends(ctx)):
            return {"greeting": self.config(c)["greeting"]}

        return r


PLUGIN = Hello()
```

```js
// ui.js
export default {
  async overview(el, c) { el.textContent = (await c.api('/data')).greeting; },   // card on the overview
  async render(root, c) { root.innerHTML = `<div class="card">${c.esc(c.t('title'))}</div>`; },
};
```

`c` offers `api`, `t` (plugin strings, falls back to the shell), `esc`, `fmt`, `chart`, `rangePicker`,
`every` (timers cleared on navigation), `confirmTyped`, `toast` and `isAdmin`. Fetch data with `c.api`: an address of the
API that the browser opens by itself, such as a link or a picture, comes in without a login.

Types of a setting: `text`, `textarea`, `number`, `bool` and `json`. A `json` setting can name its `shape`; other values are
then refused when saved: `map` (`{"text": "text"}`), `strings` (`["text"]`), `objects` (`[{...}]`) or `named` (`objects`
that each have a `name`).

Package `manifest.json` (`{"id": "hello", "version": "1.0.0"}`), `plugin.py` and `ui.js` in a zip
and install it under Admin > Plugins (needs `LAI_ALLOW_EXTERNAL_PLUGINS=1`, admin with MFA, and a
restart). External plugins run with the same rights as the app: only install code you trust.

Rules for plugins: read-only towards other services unless the user clicks an action; destructive
actions need `require_admin` and a typed confirmation; write to the audit log with `c.db.audit()`; every visible string comes in English and Dutch (`name`,
`description`, settings labels and `i18n`), and error codes returned by the API get an `err.<code>`
message in both languages.
