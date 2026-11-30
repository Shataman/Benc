# Productivity Hub

A self-hosted portal that gathers your single-file HTML tools in one place, with logins and role-based access.

- **Dashboard:** a grid of tool cards with search and category filters. Each user sees only the tools their roles allow.
- **Tool viewer:** opens a tool inside the hub with a top bar, or in a new tab.
- **Admin pages:** upload, edit, re-upload or remove tools; add, disable or delete users; add or delete roles.
- **Access control:** the server checks access on every request, including the raw tool file. Typing a URL directly won't get anyone past it.
- **Roles:** comes with `admin`, `manager`, `lead` and `tester`, and you can add more. A user can hold several roles. A tool can be shared with several roles. Admins see everything.

## Run it

```bash
cd hub
pip install -r requirements.txt
HUB_ADMIN_PASSWORD='choose-something' python app.py      # http://localhost:5000
```

On the first start it creates an `admin` user. If you don't set `HUB_ADMIN_PASSWORD`, it makes up a random password and prints it to the console.

For production:

```bash
HUB_SECURE_COOKIES=1 gunicorn -w 2 -b 0.0.0.0:8000 app:app
```

Put it behind HTTPS. Use `HUB_SECURE_COOKIES=1` only when it's served over HTTPS.

## Settings (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `HUB_DATA_DIR` | `hub/data` | Where the SQLite database, uploaded tools and secret key live. Back this folder up. |
| `HUB_ADMIN_USER` / `HUB_ADMIN_PASSWORD` | `admin` / random | First admin account. Used only when the database has no users. |
| `HUB_SECRET_KEY` | auto-generated file | Session signing key |
| `HUB_SECURE_COOKIES` | `0` | Set to `1` behind HTTPS |
| `HOST` / `PORT` | `127.0.0.1` / `5000` | Settings for the `python app.py` dev server |

## Bulk-import existing tools

```bash
cd hub
flask --app app import-tools ~/my-tools --roles tester,lead --category QA
```

This adds every `.html` file in that folder. It takes the tool name from the file name. You can fine-tune each tool afterwards under **Manage tools**.

Locked out? Run `flask --app app reset-password admin`.

## Tool isolation

By default, every tool runs in a sandbox. Its scripts work, but it runs in an isolated origin. That means a tool can't read hub data or act on the hub as whoever is viewing it.

The catch: isolated tools can't use `localStorage` or cookies. If one of your trusted tools needs them, untick **Isolate this tool** on its edit page.

## Limits

- Each tool is a single HTML file. Assets need to be inline or loaded from a CDN, because relative links to sibling files won't resolve.
- There's no rate limit on login attempts. If the hub is reachable from the internet, put it behind a reverse proxy or VPN.
