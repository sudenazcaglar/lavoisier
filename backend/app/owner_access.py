"""Run explicitly by the SQL owner, not by the hosted web service."""

from .access import SqlAccessStore, Tokens
from .config import load_settings
from .sql_data import SqlDatabase


def main():
    settings=load_settings()
    if settings.environment=="production" or settings.session_signing_key is None:
        raise SystemExit("Use a signed-in database owner and the configured signing key.")
    db=SqlDatabase(settings)
    try:
        token=SqlAccessStore(db,Tokens(settings.session_signing_key.get_secret_value())).owner_bootstrap()
    finally:
        db.close()
    print("One-time owner code (expires in 10 minutes). Do not share or save it:")
    print(token)


if __name__=="__main__":
    main()
