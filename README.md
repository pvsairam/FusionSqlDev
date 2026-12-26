# Fusion SQL Developer (Python)

UI and BI Publisher method adapted from https://github.com/pvsairam/OFSD (MIT, see LICENSE); Oracle APEX replaced by Flask.

    pip install -r requirements.txt
    python app.py              # http://127.0.0.1:5000
    set SF_DEMO=1 && python app.py   # (cmd) fake data, no Fusion pod needed

## Use
1. Click "No connection" > Add connection: name and pod URL (https://xxxx.fa.us2.oraclecloud.com).
2. Pick a sign-in method:
   - **Local** - Fusion username + password. Click **Check connection**.
   - **SSO** - click **Check connection**; a sign-in window opens, sign in the way you normally do. The very first time, use the **Fusion token** bookmark shown in the form on the pod page (the app then installs a small sign-in page so later sign-ins are automatic). The token lasts about an hour; the app asks you to sign in again when it runs out.
3. Check connection installs two small helper files in BI Publisher `My Folders/FusionSQL` (needs the **BI Author** role).
4. Write a SELECT, press Ctrl+Enter.

## Files
- `app.py`     - serves the UI + `/api`; saves connections, scripts, snippets, history in `data/store.json`
- `fusion.py`  - talks to BI Publisher (SOAP): installs the helper, runs each query through it
- `runner.py`  - demo data (SF_DEMO=1 only)
- `static/`    - the UI (`sf.js`, `sf.css`); only `api()` was changed

Not included: OAuth (admin-registered app) sign-in. `data/store.json` holds passwords and SSO tokens in plain text - keep it private.
The API only accepts requests from this app's own page on 127.0.0.1 / localhost.
Queries run as the pod's BI Publisher database user and are read-only (SELECT/WITH only).
