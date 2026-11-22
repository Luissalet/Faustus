"""Publish a lesson to the native skills, instincts or memory store."""
from services.memory.skills import GLOBAL_SKILL_OWNER
from src import instincts
from src.contracts.base import now_iso
from src.memory import MemoryStoreUnreadable
from src.owner_identity import auth_disabled, is_default_local_owner

from .store import Conflict, fingerprint, lesson_station_ids


INACTIVE_REASONS = {
    "destination_unavailable": {
        "en": "The original destination could not be found or read.",
        "es": "No se ha podido encontrar o leer el destino original.",
    },
    "skill_unpublished": {
        "en": "The skill is not published.",
        "es": "La skill no está publicada.",
    },
    "rule_proposed": {"en": "The rule is still proposed.", "es": "La regla sigue como propuesta."},
    "rule_rejected": {"en": "The rule was rejected.", "es": "La regla fue rechazada."},
    "rule_retired": {"en": "The rule was retired.", "es": "La regla está retirada."},
    "empty_instruction": {
        "en": "The destination has no instruction to send.",
        "es": "El destino no tiene instrucciones que enviar.",
    },
}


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

    def _skill_catalogue(self, owner):
        # A previous owner repair may have stamped a no-login Dojo skill with
        # the installation's admin account while leaving the lesson local.
        return self.skills.load_all() if auth_disabled() and is_default_local_owner(owner) else self.skills.load(owner=owner)

    def _skill(self, owner, lesson, skills):
        matches = [row for row in skills if row["name"] == lesson["destination_id"]]
        visible = next((row for row in matches if row["owner"] in (owner, GLOBAL_SKILL_OWNER)), None)
        if visible is not None:
            return visible
        if auth_disabled() and is_default_local_owner(owner) and lesson.get("id"):
            proven = [row for row in matches if row["owner"] and row["source"] == "dojo:" + lesson["id"]]
            if len(proven) == 1:
                return proven[0]
        return None

    def _resolve(self, owner, lesson, skills=None, *, read_only=False):
        target, ident = lesson["destination"], lesson["destination_id"]
        if target == "skill":
            skill = self._skill(owner, lesson, self._skill_catalogue(owner) if skills is None else skills)
            if skill is None:
                return "", "destination_unavailable"
            if skill["status"] != "published":
                return "", "skill_unpublished"
            instruction = "\n".join(skill["procedure"])
        elif target == "rule":
            rule = instincts.get(owner, ident, read_only=read_only)
            if rule is None:
                return "", "destination_unavailable"
            if rule["status"] != "active":
                return "", "rule_" + rule["status"]
            instruction = rule["action"]
        else:
            try:
                entries = self.memory.load_context_snapshot(owner) if read_only else self.memory.load(owner=owner)
            except MemoryStoreUnreadable:
                return "", "destination_unavailable"
            memory = next((row for row in entries if row["id"] == ident), None)
            if memory is None:
                return "", "destination_unavailable"
            instruction = memory["text"]
        return (instruction, None) if instruction.strip() else ("", "empty_instruction")

    def read(self, owner, lesson):
        return self._resolve(owner, lesson)[0]

    def lesson_views(self, owner, lessons):
        skills = self._skill_catalogue(owner) if any(item["destination"] == "skill" for item in lessons) else None
        result = []
        for item in lessons:
            _, reason = self._resolve(owner, item, skills, read_only=True)
            result.append({**item, "active": reason is None, "inactive_reason": reason,
                           "availability_reason": INACTIVE_REASONS.get(reason)})
        return result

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
            skill = self._skill(owner, lesson, self._skill_catalogue(owner))
            if skill and skill["owner"] != GLOBAL_SKILL_OWNER:
                self.skills.delete_skill(ident, owner=skill["owner"])
        elif lesson["destination"] == "rule":
            instincts.delete(owner, ident)
        else:
            records = self.memory.load_all_for_update()
            self.memory.save([row for row in records if row["id"] != ident])
            if self.vector and self.vector.healthy:
                self.vector.remove(ident)

    def for_attempt(self, owner, lessons, shared, language):
        skills = self._skill_catalogue(owner) if any(item["destination"] == "skill" for item in lessons) else None
        active = [(item["id"], self._resolve(owner, item, skills)[0]) for item in reversed(lessons)]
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
