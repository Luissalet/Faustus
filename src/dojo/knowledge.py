"""Publish a lesson to the native skills, instincts or memory store."""
from src import instincts
from src.contracts.base import now_iso

from .store import Conflict, fingerprint, lesson_station_ids


class Knowledge:
    def __init__(self, skills, memory, vector):
        self.skills = skills
        self.memory = memory
        self.vector = vector

    def publish(self, owner, ident, lesson):
        title, instruction, reason = lesson["title"], lesson["instruction"], lesson["reason"]
        target = lesson["destination"]
        source = "dojo:" + ident
        if target == "skill":
            skill = self.skills.add_skill(
                name=source.replace(":", "-"), description=title, when_to_use=", ".join(lesson_station_ids(lesson)),
                procedure=[instruction], verification=[reason], source=source,
                owner=owner, tags=["dojo"], status="published", dedupe=False,
            )
            return skill["name"]
        if target == "rule":
            rule = instincts.upsert(owner, {
                "scope": "global", "trigger": f"{title} [{source}]", "action": instruction,
                "source": source, "confidence": 1.0,
                "evidence": [{"source": lesson["evidence"], "note": reason, "at": now_iso()}],
            })
            return rule["id"]
        entry = self.memory.add_entry(instruction, source, "procedure", owner=owner, lease_days=0)
        records = self.memory.load_all_for_update()
        self.memory.save([*records, entry])
        return entry["id"]

    def index_memory(self, owner, lesson):
        if lesson["destination"] == "memory" and self.vector and self.vector.healthy:
            value = self.read(owner, lesson)
            if value:
                self.vector.add(lesson["destination_id"], value)

    def read(self, owner, lesson):
        target, ident = lesson["destination"], lesson["destination_id"]
        if target == "skill":
            return next(("\n".join(row["procedure"]) for row in self.skills.load(owner=owner)
                         if row["name"] == ident and row["status"] == "published"), "")
        if target == "rule":
            rule = instincts.get(owner, ident)
            return rule["action"] if rule and rule["status"] == "active" else ""
        return next((row["text"] for row in self.memory.load(owner=owner) if row["id"] == ident), "")

    def check_withdraw(self, owner, lesson):
        current = self.read(owner, lesson)
        if current and fingerprint(current) != lesson["destination_fingerprint"]:
            raise Conflict("The lesson destination has changed. Review it in its native library.")
        return bool(current)

    def withdraw(self, owner, lesson):
        if not self.check_withdraw(owner, lesson):
            return
        ident = lesson["destination_id"]
        if lesson["destination"] == "skill":
            self.skills.delete_skill(ident, owner=owner)
        elif lesson["destination"] == "rule":
            instincts.delete(owner, ident)
        else:
            records = self.memory.load_all_for_update()
            self.memory.save([row for row in records if row["id"] != ident])
            if self.vector and self.vector.healthy:
                self.vector.remove(ident)

    def for_attempt(self, owner, lessons, shared, language):
        active = [(item["id"], self.read(owner, item)) for item in reversed(lessons)]
        active = [(ident, instruction) for ident, instruction in active if instruction]
        context = []
        if active:
            label = "Clases del puesto" if language == "es" else "Lessons for this station"
            context.extend([label, *("- " + instruction for _, instruction in active)])
        studio = [
            {**item["evidence"][0], "trigger": item["trigger"], "action": item["action"]}
            for item in shared
        ]
        if studio:
            label = (
                "Clases compartidas del estudio. Aplica las correcciones pertinentes al encargo."
                if language == "es" else
                "Shared studio lessons. Apply relevant corrections to the assignment."
            )
            context.extend(["", label, *(f"- {item['trigger']}: {item['action']}" for item in studio)])
        shared_content = [(item["message_id"], item["trigger"], item["action"]) for item in studio]
        return ("\n\n" + "\n".join(context).lstrip("\n") if context else ""), {
            "lesson_ids": [ident for ident, _ in active],
            "studio_lessons": studio,
            "lesson_fingerprint": fingerprint([active, shared_content] if studio else active),
        }
