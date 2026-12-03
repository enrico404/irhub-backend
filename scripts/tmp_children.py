import json
import sqlite3

from app.adapters.sensors.tapo import LibraryTapoReader

db = sqlite3.connect("data/irhub.sqlite3")
db.row_factory = sqlite3.Row
rows = db.execute("select id, name, config from sensors where adapter_type = 'tapo'").fetchall()
seen: set[str] = set()
reader = LibraryTapoReader()
for row in rows:
    config = json.loads(row["config"])
    host = config.get("host")
    username = config.get("username")
    password = config.get("password", "")
    child = config.get("child_id")
    print(f"sensor {row['name']} -> child_id={child}")
    key = f"{host}|{username}"
    if key in seen:
        continue
    seen.add(key)
    children = reader.children(host, username, password)
    for item in children:
        print(
            f"  hub {host} child {item.child_id} {item.name} {item.model} "
            f"temp={item.temperature_c} humidity={item.humidity_pct}"
        )
