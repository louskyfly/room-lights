# room-lights

Faire réagir des lampes connectées Tuya / LSC Smart Connect depuis un PC, avec une interface web, des scénarios multi-lampes synchronisées, et un branchement sur les événements d'OpenCode.

Aucun cloud dans la boucle : une fois les clés locales récupérées, tout passe par le réseau local.

![Interface](docs/app.jpg)

## Ce que ça fait

- **Interface web** servie en local, utilisable depuis le téléphone : scénarios, couleur, luminosité, interrupteur par lampe.
- **15 scénarios fournis** : respirations verte/bleue/orange, erreur rouge, discothèque, police, arc-en-ciel, lever de soleil, bougie, océan, forêt, orage, feu de camp, Noël, mode nuit.
- **Éditeur de scénarios** : étapes couleur / luminosité / durée, fondus, couleurs aléatoires, répétitions, choix des lampes concernées.
- **Synchronisation** : toutes les lampes sont écrites en parallèle à chaque étape.
- **Événements OpenCode** : respiration verte à la fin d'un prompt, rouge en cas d'échec, orange quand une permission ou une question attend une réponse.
- **Notifications Windows** : une lueur bleue à chaque message WhatsApp.
- **API HTTP** pour brancher n'importe quoi d'autre.

![Éditeur](docs/editeur.jpg)

## Comment ça marche

```
OpenCode / WhatsApp / curl
        │  POST /event
        ▼
   service.py ──► tinytuya ──► lampes en TCP 6668 (réseau local)
        │
        └──► interface web + API (port 8799)
```

Les lampes sont pilotées par les datapoints Tuya : `20` marche/arrêt, `21` mode, `24` couleur `HHHHSSSSVVVV`.

## Installation

Prérequis : Python 3.10+, des appareils Tuya ou LSC Smart Connect sur le même réseau Wi-Fi 2,4 GHz.

```bash
git clone https://github.com/louskyfly/room-lights.git
cd room-lights
pip install -r requirements.txt
```

## Récupérer les clés locales

Chaque appareil Tuya chiffre son protocole local avec une clé propre. Elle s'obtient en liant le compte de l'app à un projet Tuya, ou plus simplement par l'appairage QR :

```bash
python pair.py start     # génère pair-qr.png
python pair.py poll      # après avoir scanné le QR
```

Le QR se scanne dans **Smart Life** → onglet `Moi` → icône scan. Le compte doit contenir les
appareils ; l'app LSC Smart Connect seule n'expose pas d'appairage QR, il faut passer par Smart Life.

`pair.py` remplit `devices.json` automatiquement (clés, noms, IP quand Tuya les connaît). Sinon :

```bash
python -m tinytuya scan
```

`devices.json` contient des secrets : il est dans `.gitignore`, ne le publie jamais.

## Lancer

```bash
python service.py          # service + interface sur http://127.0.0.1:8799
python service.py --list   # scénarios disponibles
python service.py --run "Discothèque"
python service.py --devices
```

Depuis le téléphone, sur le même réseau : `http://<ip-du-pc>:8799`.
La première connexion déclenche une demande du pare-feu Windows : autoriser `pythonw.exe` sur le réseau privé.

Démarrage automatique sous Windows : un raccourci dans
`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup` lançant `service.py` avec `pythonw.exe`.

## Scénarios

Un scénario est une suite d'étapes rejouée `repeat` fois :

```json
{
  "name": "Discothèque",
  "icon": "🎉",
  "repeat": 60,
  "end": "off",
  "steps": [
    { "random": true, "brightness": 95, "ms": 150 },
    { "random": true, "brightness": 95, "ms": 150 }
  ]
}
```

| Champ | Effet |
|---|---|
| `rgb` | couleur `[r, g, b]` |
| `random` | couleur tirée au hasard à chaque étape |
| `brightness` | 1–100 |
| `ms` | durée de l'étape |
| `fade` | (hérité) interpole depuis l'étape précédente |
| `snap` | changement immédiat, sans fondu (orages, stroboscopes) |
| `on` | `false` pour éteindre |
| `devices` | liste d'identifiants ; vide = toutes les lampes |
| `end` | `off` (défaut) éteint à la fin, `keep` laisse allumé, `restore` remet l'état d'avant |

Chaque étape est un **fondu** : la couleur et la luminosité glissent sur la durée `ms`,
image par image, cadencées sur l'horloge (une écriture lente décale d'une image au lieu de
casser le rythme). Pour un changement net, mettre `"snap": true`.

À la fin d'un scénario, les lampes sont **éteintes par défaut** — c'est le comportement attendu
pour les effets (discothèque, police, arc-en-ciel). Pour une ambiance qui doit rester allumée
(mode nuit, lever de soleil), mettre `"end": "keep"`, ou décocher « Éteindre à la fin » dans l'éditeur.

Les scénarios créés dans l'interface sont écrits dans `scenarios.json`.

## API

| Route | Corps | Effet |
|---|---|---|
| `GET /api/state` | — | lampes, état, scénario en cours |
| `GET /api/scenarios` | — | liste des scénarios |
| `POST /api/set` | `{ids?, on?, rgb?, brightness?}` | applique maintenant |
| `POST /api/run` | `{name}` | lance un scénario |
| `POST /api/stop` | `{}` | arrête |
| `POST /api/scenarios` | `{scenario}` | crée ou remplace |
| `POST /api/scenarios/delete` | `{name}` | supprime |
| `POST /event` | `{event}` | `success`, `failed`, `attention`, `message` |

```bash
curl -X POST http://127.0.0.1:8799/api/run \
     -H "content-type: application/json" -d '{"name":"Bougie"}'
```

## Événements OpenCode

Le plugin `opencode-plugin/index.ts` s'installe dans `~/.config/opencode/plugins/room-lights/` et
déclare le plugin dans `opencode.json` :

```json
{ "plugins": ["C:/Users/moi/.config/opencode/plugins/room-lights"] }
```

Il écoute `session.execution.succeeded` / `failed`, `permission.asked` et `form.created`, et poste sur
`http://127.0.0.1:8799/event`. Un scénario en cours a la priorité : les événements sont ignorés
jusqu'à sa fin.

## Notifications Windows

`watch-notifications.ps1` lit les notifications du système (API `UserNotificationListener`) et
déclenche l'effet `message` quand le texte ou l'app contient « WhatsApp ». À lancer au démarrage
avec `wscript.exe` pour rester sans fenêtre.

## Limites

- Windows uniquement pour les scripts fournis (démarrage, notifications). Le service et l'interface sont multiplateformes.
- Pas d'authentification sur l'interface : la garder sur le réseau local.
- Les clés locales changent si un appareil est ré-appairé : relancer `pair.py`.
- Les appareils LSC Smart Connect doivent être dans Smart Life pour l'appairage QR.
- Le rythme atteignable dépend du Wi-Fi : environ 5 à 10 écritures par seconde et par lampe.

## Licence

MIT.
