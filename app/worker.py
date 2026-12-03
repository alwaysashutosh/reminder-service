"""Dedicated notification worker process."""
import time

from app.main import SessionLocal, worker_pass


def run():
    while True:
        try:
            with SessionLocal() as db:
                worker_pass(db)
        except Exception as exc:
            print("[worker] error:", exc)
        time.sleep(2)


if __name__ == "__main__":
    run()
