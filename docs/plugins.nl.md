# Een plugin schrijven

*[English](plugins.md)*

Een plugin is een Python-klasse plus een kleine ES-module voor de interface.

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
    interval = 60  # optionele collector, seconden
    settings_schema = [  # getoond onder Beheer > Plugins
        {"key": "greeting", "type": "text", "default": "hi", "label": {"en": "Greeting", "nl": "Groet"}},
    ]
    i18n = {"en": {"title": "Hello"}, "nl": {"title": "Hallo"}}

    async def collect(self, c: Context):
        c.db.add_samples([("hello.value", 1.0)])

    def router(self):
        r = APIRouter()

        @r.get("/data")  # bereikbaar op /api/p/hello/data
        def data(_: User = Depends(current_user), c: Context = Depends(ctx)):
            return {"greeting": self.config(c)["greeting"]}

        return r


PLUGIN = Hello()
```

```js
// ui.js
export default {
  async overview(el, c) { el.textContent = (await c.api('/data')).greeting; },   // kaart op het overzicht
  async render(root, c) { root.innerHTML = `<div class="card">${c.esc(c.t('title'))}</div>`; },
};
```

`c` biedt `api`, `t` (teksten van de plugin, valt terug op de algemene teksten), `esc`, `fmt`, `chart`,
`rangePicker`, `every` (timers die bij navigeren stoppen), `confirmTyped`, `toast` en `isAdmin`. Haal gegevens op met
`c.api`: een adres van de API dat de browser zelf opent, zoals een link of een afbeelding, komt binnen zonder aanmelding.

Soorten instellingen: `text`, `textarea`, `number`, `bool` en `json`. Een `json`-instelling kan haar `shape` noemen; andere
waarden worden dan geweigerd bij het opslaan: `map` (`{"tekst": "tekst"}`), `strings` (`["tekst"]`), `objects` (`[{...}]`)
of `named` (`objects` die elk een `name` hebben).

Verpak `manifest.json` (`{"id": "hello", "version": "1.0.0"}`), `plugin.py` en `ui.js` in een zip en
installeer die onder Beheer > Plugins (vraagt `LAI_ALLOW_EXTERNAL_PLUGINS=1`, een beheerder met MFA
en een herstart). Externe plugins draaien met dezelfde rechten als de app: installeer alleen code die
je vertrouwt.

Regels voor plugins: alleen lezen tegenover andere diensten, tenzij de gebruiker op een actie klikt;
destructieve acties vragen `require_admin` en een getypte bevestiging; schrijf naar het auditlog met
`c.db.audit()`; elke zichtbare tekst bestaat in het Engels en het Nederlands (`name`, `description`,
labels van instellingen en `i18n`), en foutcodes van de API krijgen een `err.<code>`-melding in
beide talen.
