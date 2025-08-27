import json
from queue import Queue
from threading import Lock

_listeners: set[Queue] = set()
_lock = Lock()


def event_stream():
    q = Queue()
    with _lock:
        _listeners.add(q)
    try:
        while True:
            data = q.get()
            yield f"data: {data}\n\n"
    finally:
        with _lock:
            _listeners.discard(q)


def broadcast(event: dict):
    data = json.dumps(event)
    with _lock:
        listeners = list(_listeners)
    for q in listeners:
        q.put(data)
