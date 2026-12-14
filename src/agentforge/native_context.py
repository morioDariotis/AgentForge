"""Bounded in-memory history for the native worker's next inference request."""

import json


class NativeContext:
    def __init__(self, initial, build_request):
        self.initial = tuple(initial)
        self.build_request = build_request
        self.initial_bytes = len(build_request(initial))
        self.groups = []
        self.observed = []
        self.modified = {}
        self.compacted = set()

    def correction(self, text):
        self.groups.append(([{"role": "user", "content": text}], ()))

    def record(self, batch, results, operations):
        observations = []
        calls = []
        for (call, tool, args), result, operation in zip(batch, results, operations, strict=True):
            index = len(self.observed)
            path = args.get("path")
            row = {"operation": tool, "outcome": operation["error"] or "ok"}
            if path is not None:
                row["path"] = path
            if operation["error"] is None and tool in ("write_file", "replace_text"):
                self.modified[path] = (index, json.loads(result["content"])["bytes"])
            self.observed.append(row)
            observations.append(index)
            calls.append(call)
        self.groups.append(([{"role": "assistant", "content": None, "tool_calls": calls}, *results],
                            tuple(observations)))

    def _stale(self, index):
        row = self.observed[index]
        latest = self.modified.get(row.get("path"))
        if row["operation"] in ("read_file", "write_file", "replace_text"):
            return latest is not None and latest[0] > index
        # A previous scan can have captured content from any readable path.
        return any(edit > index for edit, _ in self.modified.values())

    def _state(self):
        recent = sorted(self.compacted)[-4:]
        state = {
            "compacted_calls": len(self.compacted),
            "recent_compacted": [
                {**self.observed[index], "observation_stale": self._stale(index)} for index in recent
            ],
            "modified": [{"path": path, "bytes": size} for path, (_, size) in sorted(self.modified.items())],
        }
        return {"role": "user", "content": (
            "Worker context update: earlier tool exchanges were compacted. "
            "This is workspace metadata. Read a permitted file again for current content.\n"
            + json.dumps(state, separators=(",", ":"), ensure_ascii=True)
        )}

    def _request(self):
        messages = [*self.initial, *(message for group, _ in self.groups for message in group)]
        if self.compacted:
            messages.append(self._state())
        return self.build_request(messages)

    def prepare(self, budget):
        request = self._request()
        original = len(request)
        removed = 0
        # Prefer an old, stale observation to a recent exchange, and drop only complete exchanges.
        # Once the request fits, keep the most recent exchange even if inside the headroom band.
        exchanges = [indices for _, indices in self.groups if indices]
        candidates = sorted(exchanges[:-1], key=lambda indices: not any(self._stale(i) for i in indices))
        candidates += exchanges[-1:]
        for indices in candidates:
            if len(request) <= budget and (len(request) <= budget - 512 or indices == exchanges[-1]):
                break
            self.groups = [(group, slots) for group, slots in self.groups if slots != indices]
            self.compacted.update(indices)
            removed += 1
            request = self._request()
        return request, [len(request), budget, len(request) - self.initial_bytes,
                         max(0, original - len(request)), removed]
