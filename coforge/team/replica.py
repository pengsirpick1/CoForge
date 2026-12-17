"""Compare revision ancestry rather than wall-clock time or local version numbers."""
import asyncio
from . import revision, identifier


class Replica:
    def __init__(self, store):
        self.store = store
        self.conflicts = {}

    def heads(self):
        return {(scope, row["key"]): row for scope in ("user", "project")
                for row in self.store.entries(scope, deleted=True)}

    def ingest(self, chains):
        for chain in chains:
            if not chain:
                continue
            pair = chain[-1]["scope"], chain[-1]["key"]
            for row in chain:
                revision(row)
                identifier(row["actor"])
                if (row["scope"], row["key"]) != pair:
                    raise ValueError("Mixed memory history")
            local = self.store.history(*pair)
            head = local[-1]["id"] if local else None
            if head == chain[-1]["id"]:
                continue
            ids = [r["id"] for r in chain]
            if head is not None and head not in ids:
                continue
            start = ids.index(head) + 1 if head else 0
            for r in chain[start:]:
                self.store.commit(*pair, len(local), r["text"], r["reason"], source=r["source"],
                                  evidence=r["evidence"], model=r["model"], remote=r)
                local.append(r)

    async def sync(self, post):
        local = await asyncio.to_thread(self.heads)
        known = [row["id"] for row in local.values()]
        chains = await post("memory", {"known": known, "updates": []})
        known_ids = set(known)
        self.ingest([chain for chain in chains if chain[-1]["id"] not in known_ids])
        remote = {(c[-1]["scope"], c[-1]["key"]): c for c in chains}
        conflicts = {}
        for key, latest in local.items():
            chain = remote.get(key, [])
            if any(r["id"] == latest["id"] for r in chain):
                continue  # Already equal or fast-forwarded above.
            history = await asyncio.to_thread(self.store.history, *key)
            if history[-1]["id"] != latest["id"]:
                continue  # Local revision advanced during the request. Re-evaluate next poll.
            peer = chain[-1] if chain else None
            parent = peer["id"] if peer else None
            start = next((i for i, r in enumerate(history) if r["parent"] == parent), None)
            if start is None:
                if peer:
                    conflicts[key] = (latest, peer)
                continue
            updates = [revision(r) for r in history[start:] if not r.get("replica")]
            for i in range(0, len(updates), 50):
                batch = updates[i:i+50]
                reply = await post("memory", {"known": known, "updates": batch})
                head = next((c[-1] for c in reply if (c[-1]["scope"], c[-1]["key"]) == key), None)
                if not head or head["id"] != batch[-1]["id"]:
                    if head:
                        conflicts[key] = (latest, head)
                    break
        self.conflicts = conflicts

    def resolve(self, scope, key, choice):
        if choice not in ("local", "remote") or (scope, key) not in self.conflicts:
            raise ValueError("需要已知冲突与 local 或 remote")
        local, peer = self.conflicts[scope, key]
        selected = local if choice == "local" else peer
        self.store.commit(scope, key, local["version"], selected["text"], f"人工解决分叉，选择 {choice}",
                          source="merge", evidence=[local["id"], peer["id"]], merge_parent=peer["id"])
        del self.conflicts[scope, key]
