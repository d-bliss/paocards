# PAO Cards — original Flask version

> **Looking for the current PAO Cards?** Visit
> **[paocards.com](https://paocards.com/)**. This repository preserves the
> original Flask/PythonAnywhere project for reference; it is not the codebase
> behind the current website.

PAO Cards is a focused training tool for building and practising a personal
Person–Action–Object memory system for a standard deck of playing cards.

The method turns three cards into one vivid scene: the person from card one,
the action from card two, and the object from card three. Personal, specific,
and exaggerated associations tend to be easiest to recall.

## What the application does

- Stores a private person, action, and object for all 52 cards.
- Saves the entire deck in one database transaction.
- Supports sequential, no-repeat shuffled, suit-specific, and weak-card review.
- Supports both card → PAO and PAO → card recall.
- Lets people reveal or hide with a button or the space bar.
- Records remembered/missed results and optional response times.
- Resumes an unfinished practice session across browsers.
- Runs full 52-card deck challenges with separate memorization and recall timers.
- Lets people reconstruct the shuffled order and review every correct or wrong position.
- Saves challenge history and a personal best for perfectly recalled decks.
- Searches all saved associations instantly.
- Imports and exports JSON or CSV deck backups.
- Provides password recovery codes, password changing, and account deletion.
- Includes CSRF protection, abuse limits, secure-cookie production settings,
  security headers, database constraints, and automatic migration backups.

This project began as a final project for
[Harvard CS50](https://cs50.harvard.edu/x/). It retains the small Flask and
SQLite foundation while adding a public-beta-ready product experience.

## Run locally

Python 3.11 or newer is recommended.

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SECRET_KEY="replace-this-with-a-long-random-value"
export DATABASE_URL="sqlite:///data/paocards.db"
flask --app app run
```

The application creates a new database and the standard 52-card catalog when
needed. Open `http://127.0.0.1:5000`.

Run the test suite with:

```sh
pip install pytest
pytest
```

## Production configuration

Set these variables on the host:

```text
APP_ENV=production
SECRET_KEY=<long randomly generated secret>
DATABASE_URL=sqlite:////absolute/path/on-a-persistent-volume/paocards.db
TRUSTED_HOSTS=your-domain.example
TRUST_PROXY_COUNT=1
```

`SECRET_KEY` is mandatory in production. Use a persistent disk or volume for
the SQLite file and keep the deployment to one Gunicorn worker; threads are
fine. The included `Procfile` uses one worker and four threads.

The database enables foreign keys, a five-second busy timeout, WAL journaling,
and uniqueness for each user/card pair. Schema upgrades run at startup and
create a timestamped `.backups/` copy before changing an older database.

Create an additional consistent backup at any time:

```sh
python scripts/backup.py
```

Copy backups to a second storage location. A backup on the same volume does not
protect against losing that volume.

The `/health` endpoint is available for host health checks. Flask's development
server is for local testing only; use the included Gunicorn command or the
production WSGI server supplied by PythonAnywhere.

## Repository security status

The public history was rebuilt in August 2026 to remove database snapshots,
server-session files, Python caches, and operating-system metadata that had
been committed during the original student-project phase. The old history is
retained only in a private local archive.

Do not reuse accounts, recovery codes, session data, password hashes, or
databases from the earlier beta. A future deployment should begin with a fresh
database stored outside the repository and new production secrets supplied
through the hosting environment.

## Privacy model

The application does not require an email address. A recovery code is shown
once when an account is created or the code is replaced. Saved account data
includes a user's PAO associations, practice statistics, deck-challenge times,
and challenge results. Users can export their deck and permanently delete their
account from the Account page.

Before a public launch, update the Privacy page with an operator contact method
and revision date.
