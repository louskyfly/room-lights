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

## Bandes RGBIC : longueur et modes

- **Longueur active** (DP 53) : curseur de 1 à 25 segments sur `lit papa`. La bande est
  rallumée doucement si elle était éteinte pour montrer la partie active.
- **Modes natifs** (un choix unique dans l'interface, joué sur toutes les bandes compatibles) :
  - `lit papa` : presets dreamlight sur DP 51 (`value` dans `modes.json`) ;
  - `bande led bureau` : scène animée DP 102 en fondu (`dp102` dans `modes.json`) ;
  - réglage par appareil dans `devices.json` : `"scene_dp": 51` ou `102`.
- **Règle des signaux** : seuls les appareils marqués `"signals": true` réagissent aux
  effets OpenCode / Muse / WhatsApp (ici `bande led bureau`). Les scénarios, les modes et
  le réglage manuel s'adressent à tous les appareils de la pièce.
- **Ajouter un appareil** : clé + IP dans `devices.json` ; il entre automatiquement dans
  les scénarios et le réglage direct. Ajouter `"scene_dp"` s'il gère les modes, et
  `"signals": true` seulement s'il doit signaler les prompts.

Les transitions de couleur ne mélangent jamais les teintes : la luminosité descend,
la nouvelle couleur est posée pendant que la bande est presque éteinte, puis la
luminosité remonte (pas de rose entre le rouge et le bleu).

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

## Pont Muse (Supabase)

Muse n'est pas sur le réseau local : il dépose ses signaux dans le projet Supabase
`lumen` (`https://enoijmaglzqouvebunpv.supabase.co`). Le serveur interroge en sortie
HTTPS la fonction RPC `muse_light_pull` toutes les 3 secondes, en arrière-plan, avec :

- `apikey` et `Authorization: Bearer` = **clé anon publique** (jamais de clé `service_role`) ;
- `x-muse-light-token` = jeton local long et aléatoire ;
- corps `{"p_since_id": <dernier id vu>}`.

Tout vit dans `muse_bridge.local.json` (non versionné, ignoré par git) : URL Supabase,
clé anon, jeton et dernier id vu. Au premier démarrage, le plus grand id existant est
mémorisé sans déclencher les anciens signaux. Ensuite :

- `done` → effet `success` (vert), `need` → `attention` (orange), `error` → `failed` (rouge)
- un seul déclenchement toutes les 10 s, signaux de plus de 2 min ignorés
- si Supabase est injoignable ou refuse le jeton : nouvel essai discret sans bloquer le serveur
- rien n'est exposé sur Internet : le serveur ne fait qu'une connexion sortante vers Supabase

Diagnostic : `python muse_test.py` (état + empreinte SHA-256 du jeton, jamais le jeton),
`python muse_test.py probe` (un appel RPC sans déclencher), ou `python muse_test.py done|need|error`
(test local des effets via `/event`). Le service démarre le pont automatiquement.

## Arrêt du PC et contrôle Alexa

À l'extinction ou à la fermeture de session Windows, le service remet toutes les lampes
dans un état neutre : **blanc, éteint, sans couleur mémorisée** (`21: white`, `22: 1000`,
`23: 500`, `24: 0000000003e8`). Alexa ne rallume donc plus les ampoules dans la dernière
couleur d'un scénario ou d'un effet. La remise à blanc se fait en parallèle avec un délai
court, sans bloquer l'arrêt du PC ; `python service.py --reset-white` permet de la lancer
manuellement.

## Accès distant (GitHub Pages + tunnel sortant)

Le site public est déployé par GitHub Actions sur **https://louskyfly.github.io/room-lights/**
(source `web/`, workflow `.github/workflows/pages.yml`). Il ne contient aucun secret.

Pour l'utiliser hors de chez soi :

- le service local expose une petite API séparée sur `127.0.0.1:8800` (le port LAN `8799`
  reste inchangé, sans authentification, pour le panneau local et le plugin OpenCode) ;
- toutes les routes de cette API exigent `Authorization: Bearer <jeton>` et n'acceptent que
  l'origine `https://louskyfly.github.io` (CORS) ;
- le jeton, le port et l'origine vivent dans `remote.local.json` (non versionné) ;
- `remote/start-remote.ps1`, lancé sans fenêtre au démarrage par `room-lights-remote.vbs`,
  ouvre un tunnel Cloudflare **sortant** vers `127.0.0.1:8800` (aucun port ouvert sur la box)
  et publie l'URL courante du tunnel dans un gist public qui ne sert que de pointeur ;
- la page GitHub Pages récupère cette URL, et le jeton est saisi une seule fois puis
  conservé dans le `localStorage` de l'appareil. Actions optimistes + rafraîchissement
  rapide (750 ms) pour un retour quasi immédiat.

L'URL `trycloudflare.com` change quand le tunnel redémarre (au reboot du PC) ; le gist est
mis à jour automatiquement. Si le PC est éteint, l'accès distant ne répond pas, comme attendu.

## Notifications Windows

`watch-notifications.ps1` lit les notifications du système (API `UserNotificationListener`) et
déclenche l'effet `message` quand le texte ou l'app contient « WhatsApp ». À lancer au démarrage
avec `wscript.exe` pour rester sans fenêtre.

## Limites

- Windows uniquement pour les scripts fournis (démarrage, notifications). Le service et l'interface sont multiplateformes.
- Pas d'authentification sur l'interface locale (port 8799) : la garder sur le réseau local. L'accès distant passe par l'API séparée protégée par jeton et le tunnel sortant.
- Les clés locales changent si un appareil est ré-appairé : relancer `pair.py`.
- Les appareils LSC Smart Connect doivent être dans Smart Life pour l'appairage QR.
- Le rythme atteignable dépend du Wi-Fi : environ 5 à 10 écritures par seconde et par lampe.

## Licence

MIT.
