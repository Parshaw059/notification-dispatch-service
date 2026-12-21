"""Local migration utility and an isolated demonstration with fictitious data."""
import argparse
import json
from pathlib import Path

from .db import connect, enqueue, history, migrate, publish, transaction


def demo():
    with connect(":memory:", "demo:operator") as db:
        migrate(db)
        with transaction(db):
            for channel, recipient in [
                ("email", "customer@example.invalid"),
                ("sms", "+10000000000"),
                ("whatsapp", "+10000000001"),
            ]:
                template = publish(db, "order_confirmed", channel, 1,
                                   "Order {order_id} for your {item} is confirmed.")
                job = enqueue(db, template, channel, recipient,
                              {"order_id": "DEMO-42", "item": "cotton kurta"})
                print(json.dumps({"channel": channel, "id": job, "events": history(db, job)},
                                 indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("migrate", help="apply pending migrations")
    init.add_argument("--db", type=Path, default=Path("dispatch.sqlite3"))
    commands.add_parser("demo", help="enqueue three examples in memory, without sending")
    args = parser.parse_args()
    if args.command == "demo":
        demo()
    else:
        with connect(args.db, "system:migrator") as db:
            files = migrate(db)
            print("Applied " + ", ".join(files) if files else "Database is up to date.")


if __name__ == "__main__":
    main()
