"""Dedicated polling scheduler process."""
import time

from app.main import SessionLocal, tick


def run():
    while True:
        try:
            with SessionLocal() as db:
                tick(db)
        except Exception as exc:
            print("[scheduler] error:", exc)
        time.sleep(30)


if __name__ == "__main__":
    run()
