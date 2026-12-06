# Run NexReach on its own (no laptop, no Claude login)

NexReach then lives on a server: a **dashboard** you open in the browser and an **agent** that runs all day.
Your laptop can be off.

## 1. Pick the AI (not Claude)
Set these in the host's Environment tab (never in the code or in chat):

| Name | Example |
|---|---|
| `LLM_BACKEND` | `openai` |
| `LLM_PROVIDER` | `gemini`, `groq`, `openai` or `ollama` |
| `LLM_MODEL` | the model name your provider lists |
| `LLM_CHEAP_MODEL` | optional smaller model for sorting work |
| `LLM_API_KEY` | your key from the provider's site |

Check the provider's current free limits and prices yourself before choosing.

## 2. Put the project on GitHub
Push this folder to a **private** repo. `.env` and `db.sqlite3` must never be pushed (they are in `.gitignore`).

## 3. Create it on Render (or any host that runs a web service + a worker)
1. New > Blueprint > pick the repo. It reads `render.yaml` and creates the dashboard, the agent and a database.
2. In the Environment tab add: `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` (and `_2` to `_5` for more inboxes),
   `LLM_MODEL`, `LLM_API_KEY`, `FOURSQUARE_API_KEY`, and your login: `DJANGO_SUPERUSER_USERNAME`,
   `DJANGO_SUPERUSER_EMAIL`, `DJANGO_SUPERUSER_PASSWORD`.
3. Deploy. Open the dashboard link and sign in.

The agent needs an always-on worker. Free tiers usually sleep, so expect a small monthly hosting cost.

## 4. Move your current data (optional)
On your laptop: `venv\Scripts\python manage.py dumpdata --natural-foreign --natural-primary -e contenttypes -e auth.Permission --indent 1 > data.json`
Then load it into the server's database from the host's shell: `python manage.py loaddata data.json`.
Or start fresh; the campaigns are recreated by `setup_campaigns`.

## 5. Turn the laptop agent off
Run **one** agent only. Two agents on the same database would send twice.

## Safety
- The dashboard needs your login. Keep `DEBUG=False` on the server.
- Approve-before-send still applies: nothing sends until you approve it, or until auto-approve is on.
- Keep the gentle sending limits. Hosting doesn't change Gmail's rules.
