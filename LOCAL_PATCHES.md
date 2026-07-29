# Local patches

Branche : `local/workflow-block-fixes` (basée sur `dev` de
[henrique-coder/perplexity-webui-scraper](https://github.com/henrique-coder/perplexity-webui-scraper)).

Ces correctifs ne sont pas dans upstream. Aucune issue ni PR upstream ne
traite le problème `workflow_block` / `final_sse_message` au moment de la
rédaction.

## Contexte

Objectif : exposer le chatbot web de Perplexity (endpoint interne
`/rest/sse/perplexity_ask`) comme provider OpenAI-compatible dans
Open WebUI, sans clé API officielle et sans bearer token côté client.

Symptômes de départ :

- réponses vides en non-streaming (`answer=None`) ;
- réponses tronquées à quelques lettres en streaming (`ent`, `our.`) ;
- 47 modèles affichés en statut `unknown` dans Open WebUI ;
- bearer token obligatoire à chaque requête.

## Les 6 commits

| Commit | Portée | Correctif |
|---|---|---|
| `47ad98f` | `core/`, `_internal/` | Terminaison du flux SSE + parsing des blocs schématisés |
| `3e87d80` | `api/routes/completions.py` | Émettre le texte complet, pas seulement le dernier fragment |
| `f6e2848` | `api/auth.py` | Cookie de session en repli quand l'en-tête `Authorization` est absent |
| `6b2f4a9` | `api/routes/models.py`, `api/schemas/response.py` | Filtrer les modèles non testés + `created` réel |
| `f196a7b` | `core/parser.py`, `core/conversation.py` | Streamer les deltas `markdown_block` intermédiaires |
| `03380c2` | `api/routes/completions.py` | Libérer la boucle d'événements pour flusher au fil de l'eau |

### 1. Terminaison du flux SSE (`47ad98f`)

**Cause racine.** Perplexity émet une trame intermédiaire portant
`"final": true` plusieurs trames *avant* celle portant
`"final_sse_message": true`. C'est la seconde qui contient la réponse.

Sortir de la boucle sur `data.get("final")` la quittait donc trop tôt :
`conversation.answer` restait `None`.

- `conversation.py` : sortie sur `final_sse_message` dans `_complete()` et
  `_stream()`.
- `conversation.py` : `init_search()` désactivé — `GET /search/new` renvoie
  désormais 403 et n'est pas requis pour que `ask` aboutisse.
- `constants.py` : `USE_SCHEMATIZED_API = True` (ce que le client web
  envoie réellement).
- `parser.py` : ajout de `_process_blocks()` pour lire la forme
  `blocks[].workflow_block.steps[].items[].payload.text_payload.text`, et
  collecter les sources depuis `sources_payload`. Les `blocks` ne sont
  consultés que si `"text"` est absent, afin de préserver la priorité du
  chemin existant `step_type == "FINAL"`.

### 2. Texte complet en streaming (`3e87d80`)

`_stream_response()` privilégiait `response.last_chunk` sur
`response.answer`. Perplexity livre la réponse sous forme de liste de
fragments (ex. `["Bonj", "our."]`) : `last_chunk` n'est que le dernier.
Le diff `commonprefix` calculait alors un delta contre un accumulateur
vide et n'émettait que ce fragment — d'où les réponses de 3 lettres.

### 3. Cookie en repli (`f6e2848`)

Ordre de recherche lorsque l'en-tête est absent ou malformé :

1. `$PERPLEXITY_COOKIE_FILE`
2. `./.perplexity_cookie`
3. `~/.perplexity_cookie`
4. `~/projets/perplexity-proxy/.perplexity_cookie`

Un bearer token explicite reste prioritaire : les appelants existants ne
sont pas affectés.

### 4. Filtrage des modèles (`6b2f4a9`)

Le registre contient 74 modèles, dont 47 alias legacy en statut `unknown`
(`openai/gpt4o`, `anthropic/claude2`, `google/gemini25pro`…).

`ModelObject.created` valait `0` en dur : les clients qui rendent ce champ
comme une date résolvent epoch 0 en 1970 et affichent « unknown ».

Le filtrage ne touche que le catalogue. La résolution dans
`/v1/chat/completions` est inchangée : un id filtré est rejeté avec le
HTTP 400 habituel.

### 5. Deltas intermédiaires perdus (`f196a7b`)

Pendant la génération, Perplexity émet des trames dont le champ `text` ne
contient que les métadonnées d'étapes pro-search (**aucune étape `FINAL`**),
tandis que les deltas de la réponse vivent dans
`blocks[].markdown_block.chunks` avec `progress == "IN_PROGRESS"`.

`process_sse_data()` atteignait d'abord la branche `text`, n'y trouvait pas
d'étape `FINAL`, et retournait vide — toutes les trames intermédiaires
étaient donc jetées. Mesuré sur l'API : Perplexity envoyait du contenu entre
1.79s et 4.47s, mais le proxy n'émettait rien avant 5.81s.

- `parser.py` : ajout de `_process_markdown_blocks()`, consulté **avant** la
  branche `text`.
- `conversation.py` : les trames `IN_PROGRESS` ne portent que les fragments
  nouvellement produits (`chunk_starting_offset` est un index de *chunk*, pas
  de caractère). Elles sont marquées `_markdown_incremental` dans `raw_data`
  et **concaténées** au lieu de remplacer l'accumulateur — sinon chaque
  fragment écrasait le précédent, ce qui recréait le bug de troncature.

La trame terminale `DONE` répète la liste complète et ajoute un champ
`answer` assemblé : non marquée, elle reste autoritaire et remplace
l'accumulateur.

### 6. Boucle d'événements bloquée (`03380c2`)

`_stream_response()` itérait la `Conversation` de façon **synchrone** depuis
un générateur `async`. `Conversation.__iter__` fait des lectures réseau
bloquantes : la boucle d'événements ne reprenait jamais la main entre deux
trames, donc uvicorn ne pouvait rien flusher avant la fin.

Résultat : même avec la bibliothèque qui streamait correctement, tous les
deltas SSE arrivaient d'un coup — 42 événements en 15 ms, à t+6.19s. C'est
du SSE valide, mais Open WebUI affichait un panneau vide six secondes puis
collait la réponse entière, sans effet machine à écrire.

`_iter_responses()` draine l'itérateur bloquant dans un thread worker et
transmet chaque trame à la boucle via une `asyncio.Queue` avec
`call_soon_threadsafe`. Les exceptions levées dans le thread sont
retransmises et relancées dans le contexte de l'appelant, de sorte que la
gestion d'erreur reste inchangée.

Après correctif : premier delta à 1.79s au lieu de 6.19s, deltas étalés sur
2.59s.

## Configuration

| Variable | Défaut | Effet |
|---|---|---|
| `PERPLEXITY_MODEL_STATUSES` | `available,unstable` | Statuts exposés par `/v1/models`. `available` → 20 modèles ; `available,unstable` → 27 ; `available,unstable,unknown` → 74 |
| `PERPLEXITY_COOKIE_FILE` | *(non défini)* | Chemin explicite du fichier cookie, testé en premier |
| `PERPLEXITY_SESSION_TOKEN` | *(non défini)* | Token lu par la CLI au démarrage |

## Démarrage

```bash
cd ~/projets/perplexity-webui-scraper
source venv/bin/activate
PERPLEXITY_SESSION_TOKEN="$(cat ~/projets/perplexity-proxy/.perplexity_cookie)" \
  perplexity-webui-scraper api --host 0.0.0.0 --port 8000
```

Dans Open WebUI : provider OpenAI vers `http://<hôte>:8000/v1`, clé API
vide.

## Piège : install éditable

Le `venv` a été copié depuis `/tmp` lors de la mise au point. L'install
éditable pointait donc encore vers `/tmp/perplexity-webui-scraper/src`, et
le serveur chargeait l'ancien code malgré les correctifs — plusieurs
cycles de débogage ont été perdus là-dessus.

Après tout déplacement du projet, réinstaller et vérifier :

```bash
pip install -e ".[api]" --no-deps --force-reinstall
python3 -c "import perplexity_webui_scraper, os; print(os.path.dirname(perplexity_webui_scraper.__file__))"
```

Le chemin affiché doit être sous `~/projets/`, pas `/tmp`.

## Vérification

```bash
# Non-streaming — attendu : "4"
curl -s -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"perplexity/best","messages":[{"role":"user","content":"What is 2+2?"}]}'

# Streaming — attendu : plusieurs deltas, pas un fragment unique
curl -s -N -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"perplexity/best","messages":[{"role":"user","content":"Write 3 sentences about Montreal"}],"stream":true}'

# Catalogue — attendu : 27
curl -s http://localhost:8000/v1/models | python3 -c "import sys,json; print(len(json.load(sys.stdin)['data']))"
```

Résultats mesurés sur l'API en production :

- non-streaming : `"4"` ;
- streaming (3 phrases) : 25 deltas / 349 caractères ;
- streaming (court) : `"Bon"` → `"jour"` ;
- **streaming progressif : premier delta à 1.79s, deltas étalés sur 2.59s** ;
- sans en-tête `Authorization` : HTTP 200 ;
- `openai/gpt4o` (filtré) : HTTP 400 ;
- multi-tours via `thread_uuid` : contexte conservé.

### Vérifier que le streaming est bien progressif

Un `curl` classique n'expose pas le *timing* : les deltas peuvent tous
arriver d'un coup et la sortie paraîtra identique. Horodater chaque trame :

```bash
curl -N -s -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"perplexity/best","messages":[{"role":"user","content":"Count slowly: one two three four five six seven eight nine ten"}],"stream":true}' \
  | while IFS= read -r line; do
      case "$line" in
        data:*) printf '%s  %.60s\n' "$(date +%S.%N | cut -c1-6)" "$line" ;;
      esac
    done
```

Les horodatages doivent s'étaler sur plusieurs secondes. S'ils tiennent tous
dans quelques millisecondes, la boucle d'événements est de nouveau bloquée
(voir correctif 6).

## Rebaser sur upstream

```bash
git fetch origin
git rebase origin/dev
```

Surveiller `core/parser.py` et `core/conversation.py` : ce sont les
fichiers qu'upstream est le plus susceptible de modifier si le format SSE
change à nouveau.
