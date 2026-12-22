"""One model copy, many live conversations.

The demo's backend allows one full-duplex conversation per loaded model. This wrapper lets
several conversations share one copy of the weights (about 21 GB) on one GPU:

  * every conversation keeps its own state: the LLM's KV cache (inside its own DuplexCapability),
    the audio encoder's streaming cache, the audio processor's buffers, the TTS caches and the
    vocoder's stream caches;
  * the model runs one conversation's step at a time; before a step that conversation's state is
    swapped onto the shared model objects, and after it the state is saved again.

This is time-sharing, not batching: steps take turns on the GPU instead of going through it in one
pass. It shows how many users one copy of the weights can keep up with, and needs no change to the
model code. Run it exactly like `python -m py_backend.server ...`, with LIVEX_MAX_SESSIONS set.
"""
import copy
import logging
import os
import sys
import threading
import time

sys.path.insert(0, "/app")

import torch  # noqa: E402

import py_backend.server as srv  # noqa: E402

logger = logging.getLogger("livex.shared")
MAX_SESSIONS = int(os.environ.get("LIVEX_MAX_SESSIONS", "4"))

_MODULE_INTERNALS = {
    "_parameters", "_buffers", "_modules", "_non_persistent_buffers_set", "_backward_pre_hooks",
    "_backward_hooks", "_forward_hooks", "_forward_hooks_with_kwargs", "_forward_hooks_always_called",
    "_forward_pre_hooks", "_forward_pre_hooks_with_kwargs", "_state_dict_hooks", "_state_dict_pre_hooks",
    "_load_state_dict_pre_hooks", "_load_state_dict_post_hooks", "_is_full_backward_hook", "training",
    "_compiled_call_impl",
}


def _trackable(k, v):
    return k not in _MODULE_INTERNALS and not isinstance(v, (torch.nn.Module, torch.nn.Parameter))


def _fresh_copy(v):
    # containers get their own copy so one conversation's in-place edits don't leak into another
    if isinstance(v, (list, dict, set)):
        return copy.copy(v)
    return v


class StateSwapper:
    """Saves and restores the per-conversation attributes of every object on the model."""

    def __init__(self, backend):
        self.backend = backend
        proc = backend.processor                      # UnifiedProcessor
        proc.set_duplex_mode()                        # switch mode once now, never mid-conversation
        self.model = proc.model
        objs, seen = [], set()

        def add(o):
            if o is not None and hasattr(o, "__dict__") and id(o) not in seen:
                seen.add(id(o))
                objs.append(o)

        add(backend)
        add(proc)
        add(getattr(proc, "_duplex_view", None))
        for m in self.model.modules():
            add(m)
        tok = getattr(getattr(self.model, "tts", None), "audio_tokenizer", None)

        def walk(o, depth):                           # the vocoder may not be an nn.Module
            add(o)
            if depth == 0:
                return
            for v in list(vars(o).values()):
                if isinstance(v, torch.nn.Module):
                    for m in v.modules():
                        add(m)
                elif hasattr(v, "__dict__") and not isinstance(v, (torch.Tensor, type)) and \
                        type(v).__module__ not in ("builtins",) and not callable(v):
                    walk(v, depth - 1)

        if tok is not None:
            walk(tok, 2)
        self.objs = objs
        self.fresh = [{k: v for k, v in vars(o).items() if _trackable(k, v)} for o in objs]
        self.fresh_processor = self.model.processor
        self.lock = threading.RLock()
        self.current = None
        self.swap_ms = []
        logger.info("[shared] tracking state on %d objects; up to %d conversations per model copy",
                    len(objs), MAX_SESSIONS)

    # --- state moves -------------------------------------------------------------------
    def _load(self, states):
        for o, st in zip(self.objs, states):
            d = o.__dict__
            for k in [k for k, v in d.items() if k not in st and _trackable(k, v)]:
                del d[k]
            d.update(st)

    def _save(self):
        return [{k: v for k, v in vars(o).items() if _trackable(k, v)} for o in self.objs]

    def new_state(self):
        """A clean state for a new conversation, with its own processor and DuplexCapability."""
        from MiniCPMO45.modeling_minicpmo_unified import DuplexCapability

        with self.lock:
            self._evict()
            self._load([{k: _fresh_copy(v) for k, v in st.items()} for st in self.fresh])
            m = self.model
            m.processor = copy.deepcopy(self.fresh_processor)
            m.duplex = DuplexCapability(model=m, device=str(next(m.llm.parameters()).device),
                                        **getattr(m, "_duplex_config", {}))
            return self._save()

    def _evict(self):
        if self.current is not None and not self.current.closed:
            self.current.states = self._save()
        self.current = None

    def run(self, ctx, fn, *a, **kw):
        with self.lock:
            if self.current is not ctx:
                t = time.perf_counter()
                self._evict()
                self._load(ctx.states)
                self.current = ctx
                self.swap_ms.append((time.perf_counter() - t) * 1000)
            return fn(*a, **kw)


class Ctx:
    def __init__(self, states):
        self.states = states
        self.closed = False


class SessionBackend:
    """Looks like the backend to one BackendProtocolSession, but runs every call on that
    conversation's own state."""

    def __init__(self, real, swapper):
        self._real, self._swapper, self._ctx = real, swapper, None

    def _ensure(self):
        if self._ctx is None:
            self._ctx = Ctx(self._swapper.new_state())
        return self._ctx

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if not callable(attr):
            return attr

        def call(*a, **kw):
            ctx = self._ensure()
            out = self._swapper.run(ctx, attr, *a, **kw)
            if name == "duplex_cleanup":
                ctx.closed = True
                if self._swapper.current is ctx:
                    self._swapper.current = None
            return out

        return call

    def metrics(self):
        try:
            m = dict(self._real.metrics() or {})
        except Exception:
            m = {}
        sw = self._swapper.swap_ms[-50:]
        if sw:
            m["state_swap_ms"] = round(sum(sw) / len(sw), 2)
        return m


# --- patch the demo's backend server ---------------------------------------------------
_swapper = None


async def _register(self, session):
    async with self.lock:
        if len(self.sessions) >= MAX_SESSIONS:
            raise RuntimeError(f"backend is full ({MAX_SESSIONS} conversations)")
        self.sessions[session.session_id] = session
        if self.active_session_id is None:
            self.active_session_id = session.session_id


async def _forget(self, session_id):
    async with self.lock:
        self.sessions.pop(session_id, None)
        if self.active_session_id == session_id:
            self.active_session_id = next(iter(self.sessions), None)


_orig_init = srv.BackendProtocolSession.__init__


def _session_init(self, *, session_id, mode, backend, ws, state):
    global _swapper
    if mode == "full_duplex":
        if _swapper is None:
            _swapper = StateSwapper(backend)
        backend = SessionBackend(backend, _swapper)
    _orig_init(self, session_id=session_id, mode=mode, backend=backend, ws=ws, state=state)


srv.BackendServerState.register = _register
srv.BackendServerState.forget = _forget
srv.BackendProtocolSession.__init__ = _session_init

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    srv.main()
